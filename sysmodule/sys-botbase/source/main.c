#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/errno.h>
#include <arpa/inet.h>
#include <unistd.h>
#include <math.h>
#include <switch.h>
#include "commands.h"
#include "args.h"
#include "util.h"
#include "freeze.h"
#include "reboot_core.h"
#include <poll.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <stdarg.h>

#define TITLE_ID 0x430000000000000B
#define HEAP_SIZE 0x00200000
#define THREAD_SIZE 0x8000   /* nx-autodev: was 0x1A000 x4 (425 KB of the 2 MiB heap) for the freeze / touch / key / click threads; the key / click threads are now created on first use, the freeze thread only with allow_memory */
#define VERSION_S "2.5"
#define AX_KIT_VERSION "0.9.0"   // reported by rebootCaps (kit=)
static char* g_cap_buf; static const u64 CAP_SIZE = 0x7D000;   // nx-autodev: the debug capture needs the stock 0x7D000 buffer (smaller sizes are refused with rc 0x668ce); reserved ONCE at start, before the heap fragments, never freed

typedef enum {
    Active = 0,
    Exit = 1,
    Idle = 2,
    Pause = 3
} FreezeThreadState;

Thread freezeThread, touchThread, keyboardThread, clickThread;

// prototype thread functions to give the illusion of cleanliness
void sub_freeze(void* arg);
void sub_touch(void* arg);
void sub_key(void* arg);
void sub_click(void* arg);

// locks for thread
Mutex freezeMutex, touchMutex, keyMutex, clickMutex;

// events for releasing or idling threads
FreezeThreadState freeze_thr_state = Active;
u8 clickThreadState = 0; // 1 = break thread
// key and touch events currently being processed
KeyData currentKeyEvent = { 0 };
TouchData currentTouchEvent = { 0 };
char* currentClick = NULL;

// for cancelling the touch/click thread
u8 touchToken = 0;
u8 clickToken = 0;

// fd counters and max size
int fd_count = 0;
int fd_size = 5;

// we aren't an applet
u32 __nx_applet_type = AppletType_None;

// libnx opens 3 fsp-srv sessions by default. Atmosphere's fs.mitm has 61 for the whole console, so a resident module
// should hold as few as possible (the switch-examples sysmodule template also uses 1).
u32 __nx_fs_num_sessions = 1;

// we override libnx internals to do a minimal init
void __libnx_initheap(void)
{
    static u8 inner_heap[HEAP_SIZE];
    extern void* fake_heap_start;
    extern void* fake_heap_end;

    // Configure the newlib heap.
    fake_heap_start = inner_heap;
    fake_heap_end = inner_heap + sizeof(inner_heap);
}

void __appInit(void)
{
    Result rc;
    svcSleepThread(20000000000L);
    rc = smInitialize();
    if (R_FAILED(rc))
        fatalThrow(rc);
    if (hosversionGet() == 0) {
        rc = setsysInitialize();
        if (R_SUCCEEDED(rc)) {
            SetSysFirmwareVersion fw;
            rc = setsysGetFirmwareVersion(&fw);
            if (R_SUCCEEDED(rc))
                hosversionSet(MAKEHOSVERSION(fw.major, fw.minor, fw.micro));
            setsysExit();
        }
    }
    rc = pmdmntInitialize();
    if (R_FAILED(rc))
        fatalThrow(rc);
    rc = ldrDmntInitialize();
    if (R_FAILED(rc))
        fatalThrow(rc);
    rc = pminfoInitialize();
    if (R_FAILED(rc))
        fatalThrow(rc);
    SocketInitConfig socketConfig = *socketGetDefaultInitConfig();
    socketConfig.sb_efficiency = 1;
    socketConfig.tcp_tx_buf_size = 0x4000;   // 0.8.5: smaller initial buffers (they still grow to the max on demand): more client sockets in the same pool
    socketConfig.tcp_rx_buf_size = 0x4000;
    rc = socketInitialize(&socketConfig);
    if (R_FAILED(rc))
        fatalThrow(rc);
    rc = capsscInitialize();
    if (R_FAILED(rc))
        fatalThrow(rc);
    rc = viInitialize(ViServiceType_Default);
    if (R_FAILED(rc))
        fatalThrow(rc);
}

void __appExit(void)
{
    smExit();
    nsExit();
    audoutExit();
    socketExit();
    viExit();
}

u64 mainLoopSleepTime = 0;   // nx-autodev: was 50 ms; poll() blocks while idle, a sleep only adds latency after each command
u64 freezeRate = 3;
bool debugResultCodes = false;

bool echoCommands = false;

// 0.6.6: quiet while idle. The touch / key / clickSeq workers used to poll every 1 ms (upstream: ~1000 wakes/s on core
// 3 for the whole uptime, also while a game runs). They now block on an auto-clear event that the command signals, so
// an idle worker never wakes and a new command starts at once (no 1 ms polling delay). ax_wakes counts every wake of
// the sysmodule's threads (sysinfo wakes=).
static UEvent ax_touch_ev, ax_key_ev, ax_click_ev;
static volatile u32 ax_wakes;

// 0.6.3: these return 0 when the previous action still runs (the worker holds the mutex for the whole action; a blocking
// mutexLock here froze the main loop until it ended, e.g. a long touchHold). The caller frees its data and answers busy.
int makeTouch(HidTouchState* state, u64 sequentialCount, u64 holdTime, bool hold)
{
    if (!mutexTryLock(&touchMutex)) return 0;
    if (currentTouchEvent.state == 1) { mutexUnlock(&touchMutex); return 0; }
    memset(&currentTouchEvent, 0, sizeof currentTouchEvent);
    currentTouchEvent.states = state;
    currentTouchEvent.sequentialCount = sequentialCount;
    currentTouchEvent.holdTime = holdTime;
    currentTouchEvent.hold = hold;
    touchToken = 0;   // 0.6.6: a touchCancel sent while idle must not cancel this new touch
    currentTouchEvent.state = 1;
    mutexUnlock(&touchMutex);
    ueventSignal(&ax_touch_ev);
    return 1;
}

int makeKeys(HiddbgKeyboardAutoPilotState* states, u64 sequentialCount)
{
    if (!mutexTryLock(&keyMutex)) return 0;
    if (currentKeyEvent.state == 1) { mutexUnlock(&keyMutex); return 0; }
    memset(&currentKeyEvent, 0, sizeof currentKeyEvent);
    currentKeyEvent.states = states;
    currentKeyEvent.sequentialCount = sequentialCount;
    currentKeyEvent.state = 1;
    mutexUnlock(&keyMutex);
    ueventSignal(&ax_key_ev);
    return 1;
}

int makeClickSeq(char* seq)
{
    if (!mutexTryLock(&clickMutex)) return 0;
    if (currentClick != NULL) { mutexUnlock(&clickMutex); return 0; }
    clickToken = 0;   // 0.6.6: a clickCancel sent while idle must not cancel this new sequence
    currentClick = seq;
    mutexUnlock(&clickMutex);
    ueventSignal(&ax_click_ev);
    return 1;
}
#define AX_BUSY(what) printf("ERR busy (" what " still running)\n")

// unlock_once moved to autodev_ext.h (0.3.3: non-blocking state machine with a theme-independent screen classifier)

#include <malloc.h>
#include "autodev_ext.h"

// give the fs session back once no file command ran for 2 s (main loop only, so never in the middle of a command).
static void ax_sd_idle(void) {
    if (!ax_sd_ok || ax_un.active || ax_au_busy || ax_au_tx_busy || ax_vp_busy) return;
    if (armTicksToNs(armGetSystemTick() - ax_sd_last) < 2000000000ull) return;
    fsdevUnmountDevice("sdmc"); fsExit(); ax_sd_ok = 0;
}
// key / clickSeq threads: created on the first command that needs them (saves 2 x 32 KB of heap otherwise)
static int ax_key_thr, ax_click_thr;
static void ax_need_thread(int click) {
    int* f = click ? &ax_click_thr : &ax_key_thr;
    if (*f) return;
    Thread* t = click ? &clickThread : &keyboardThread;
    Result r = click ? threadCreate(t, sub_click, (void*)currentClick, NULL, THREAD_SIZE, 0x2C, -2)
                     : threadCreate(t, sub_key, (void*)&currentKeyEvent, NULL, THREAD_SIZE, 0x2C, -2);
    if (R_SUCCEEDED(r) && R_SUCCEEDED(threadStart(t))) *f = 1;
}
int argmain(int argc, char** argv)
{
    if (argc == 0)
        return 0;
    if (ax_gate(argc, argv))   // 0.3.3: optional auth token, memory-command gate, input ownership
        return 0;
    if (ax_cmd(argc, argv))   // nx-autodev commands (screen grid, binary capture, sysinfo, SD files)
        return 0;

    if (!strcmp(argv[0], "key") || !strcmp(argv[0], "keyMod") || !strcmp(argv[0], "keyMulti")) ax_need_thread(0);
    if (!strcmp(argv[0], "clickSeq")) ax_need_thread(1);

    // nx-autodev: reboot from the sysmodule (no applet launch, so it works at any R+A launch count). Logic = reboot_core.h.
    //   rebootCaps                                    -> "rebootTo 1 ... kit=<version>" (identifies this build to swkit)
    //   rebootTo <entry> <list> [dry] [nounlock] [payload] [kipmatch=<s>] [hw=erista|mariko]   (Erista: plain spsmShutdown reboot when hekate autoboots that entry; payload = old bpc:ams route)
    if (!strcmp(argv[0], "rebootCaps"))
    {
        printf("rebootTo 1 <entry> <list> [dry] [nounlock] [payload] [kipmatch=s] [hw=s] [nandany] [chainok] bootInfo uptime=%llu kit=" AX_KIT_VERSION " auth=%d memory=%d\n", (unsigned long long)(armGetSystemTick() / armGetSystemTickFreq()), ax_token_len ? 1 : 0, ax_mem_allowed);   // uptime (s since the console's boot) lets the PC verify a reboot by the uptime reset
        return 0;
    }
    if (!strcmp(argv[0], "bootInfo"))   // 0.4.2: hekate entries, NAND mode, reboot chain (for swkit setup)
    {
        if (!ax_sd()) { printf("ERR sdmc mount failed\n"); return 0; }
        boot_info();
        return 0;
    }
    if (!strcmp(argv[0], "rebootTo"))
    {
        if (argc < 3) { printf("[reboot] usage: rebootTo <entry> <list> [dry] [nounlock] [kipmatch=s] [hw=erista|mariko]\n"); return 0; }
        int r_entry = atoi(argv[1]), r_list = atoi(argv[2]) & 1, r_dry = 0, r_nounlock = 0, r_payload = 0;
        const char* r_kip = ""; const char* r_hw = NULL; int r_nandany = 0, r_chainok = 0;   // 0.4.2: kip guard opt-in
        for (int i = 3; i < argc; i++)
        {
            if (!strcmp(argv[i], "dry")) r_dry = 1;
            else if (!strcmp(argv[i], "nounlock")) r_nounlock = 1;
            else if (!strcmp(argv[i], "payload")) r_payload = 1;
            else if (!strcmp(argv[i], "nandany")) r_nandany = 1;
            else if (!strcmp(argv[i], "chainok")) r_chainok = 1;
            else if (!strncmp(argv[i], "kipmatch=", 9)) r_kip = argv[i] + 9;
            else if (!strncmp(argv[i], "hw=", 3)) r_hw = argv[i] + 3;
        }
        // 0.3.1: share the kit's persistent sdmc mount (0.3.0 mounted again here and failed with 0x559 after any file command)
        if (!ax_sd()) { printf("[reboot] sdmc mount failed, aborting\n"); return 0; }
        printf("[reboot] nx-autodev rebootTo entry=%d list=%d%s%s\n", r_entry, r_list, r_dry ? " dry" : "", r_nounlock ? " nounlock" : "");
        fflush(stdout);
        int issued = reboot_run(r_entry, r_list, r_kip, r_dry, r_hw, r_nounlock, r_payload, r_nandany, r_chainok);
        if (issued) { ax_sd_ok = 0; fsExit(); printf("[reboot] reboot call issued, console still running\n"); }   // reboot_run unmounted sdmc
        return 0;
    }

    //peek <address in hex or dec> <amount of bytes in hex or dec>
    if (!strcmp(argv[0], "peek"))
    {
        if (argc != 3)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 offset = parseStringToInt(argv[1]);
        u64 size = parseStringToInt(argv[2]);
        peekInfinite(meta.heap_base + offset, size);
    }

    if (!strcmp(argv[0], "peekMulti"))
    {
        if (argc < 3 || argc % 2 == 0)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 itemCount = (argc - 1) / 2;
        u64 offsets[itemCount];
        u64 sizes[itemCount];

        for (int i = 0; i < itemCount; ++i)
        {
            offsets[i] = meta.heap_base + parseStringToInt(argv[(i * 2) + 1]);
            sizes[i] = parseStringToInt(argv[(i * 2) + 2]);
        }
        peekMulti(offsets, sizes, itemCount);
    }

    if (!strcmp(argv[0], "peekAbsolute"))
    {
        if (argc != 3)
            return 0;

        u64 offset = parseStringToInt(argv[1]);
        u64 size = parseStringToInt(argv[2]);
        peekInfinite(offset, size);
    }

    if (!strcmp(argv[0], "peekAbsoluteMulti"))
    {
        if (argc < 3 || argc % 2 == 0)
            return 0;

        u64 itemCount = (argc - 1) / 2;
        u64 offsets[itemCount];
        u64 sizes[itemCount];

        for (int i = 0; i < itemCount; ++i)
        {
            offsets[i] = parseStringToInt(argv[(i * 2) + 1]);
            sizes[i] = parseStringToInt(argv[(i * 2) + 2]);
        }
        peekMulti(offsets, sizes, itemCount);
    }

    if (!strcmp(argv[0], "peekMain"))
    {
        if (argc != 3)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 offset = parseStringToInt(argv[1]);
        u64 size = parseStringToInt(argv[2]);
        peekInfinite(meta.main_nso_base + offset, size);
    }

    if (!strcmp(argv[0], "peekMainMulti"))
    {
        if (argc < 3 || argc % 2 == 0)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 itemCount = (argc - 1) / 2;
        u64 offsets[itemCount];
        u64 sizes[itemCount];

        for (int i = 0; i < itemCount; ++i)
        {
            offsets[i] = meta.main_nso_base + parseStringToInt(argv[(i * 2) + 1]);
            sizes[i] = parseStringToInt(argv[(i * 2) + 2]);
        }
        peekMulti(offsets, sizes, itemCount);
    }

    //poke <address in hex or dec> <data in hex or dec>
    if (!strcmp(argv[0], "poke"))
    {
        if (argc != 3)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 offset = parseStringToInt(argv[1]);
        u64 size = 0;
        u8* data = parseStringToByteBuffer(argv[2], &size);
        poke(meta.heap_base + offset, size, data);
        free(data);
    }

    if (!strcmp(argv[0], "pokeAbsolute"))
    {
        if (argc != 3)
            return 0;

        u64 offset = parseStringToInt(argv[1]);
        u64 size = 0;
        u8* data = parseStringToByteBuffer(argv[2], &size);
        poke(offset, size, data);
        free(data);
    }

    if (!strcmp(argv[0], "pokeMain"))
    {
        if (argc != 3)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 offset = parseStringToInt(argv[1]);
        u64 size = 0;
        u8* data = parseStringToByteBuffer(argv[2], &size);
        poke(meta.main_nso_base + offset, size, data);
        free(data);
    }

    //click <buttontype>
    if (!strcmp(argv[0], "click"))
    {
        if (argc != 2)
            return 0;
        HidNpadButton key = parseStringToButton(argv[1]);
        click(key);
    }

    //clickSeq <sequence> eg clickSeq A,W1000,B,W200,DUP,W500,DD,W350,%5000,1500,W2650,%0,0 (some params don't parse correctly, such as DDOWN so use the alt)
    //syntax: <button>=click, 'W<number>'=wait/sleep thread, '+<button>'=press button, '-<button>'=release button, '%<x axis>,<y axis>'=move L stick <x axis, y axis>, '&<x axis>,<y axis>'=move R stick <x axis, y axis> 
    if (!strcmp(argv[0], "clickSeq"))
    {
        if (argc != 2)
            return 0;

        u64 sizeArg = strlen(argv[1]) + 1;
        char* seqNew = malloc(sizeArg);
        if (seqNew == NULL) {
            printf("\n");
            return 0;
        }
        strcpy(seqNew, argv[1]);
        if (!makeClickSeq(seqNew)) { free(seqNew); AX_BUSY("clickSeq"); }
    }

    if (!strcmp(argv[0], "clickCancel"))
        clickToken = 1;

    //hold <buttontype>
    if (!strcmp(argv[0], "press"))
    {
        if (argc != 2)
            return 0;
        HidNpadButton key = parseStringToButton(argv[1]);
        press(key);
    }

    //release <buttontype>
    if (!strcmp(argv[0], "release"))
    {
        if (argc != 2)
            return 0;
        HidNpadButton key = parseStringToButton(argv[1]);
        release(key);
    }

    //setStick <left or right stick> <x value> <y value>
    if (!strcmp(argv[0], "setStick"))
    {
        if (argc != 4)
            return 0;

        int side = 0;
        if (!strcmp(argv[1], "LEFT")) {
            side = JOYSTICK_LEFT;
        }
        else if (!strcmp(argv[1], "RIGHT")) {
            side = JOYSTICK_RIGHT;
        }
        else {
            return 0;
        }

        int dxVal = strtol(argv[2], NULL, 0);
        if (dxVal > JOYSTICK_MAX) dxVal = JOYSTICK_MAX; //0x7FFF
        if (dxVal < JOYSTICK_MIN) dxVal = JOYSTICK_MIN; //-0x8000
        int dyVal = strtol(argv[3], NULL, 0);
        if (dyVal > JOYSTICK_MAX) dyVal = JOYSTICK_MAX;
        if (dyVal < JOYSTICK_MIN) dyVal = JOYSTICK_MIN;

        setStickState(side, dxVal, dyVal);
    }

    //detachController
    if (!strcmp(argv[0], "detachController"))
    {
        detachController();
    }
    if (!strcmp(argv[0], "game"))
    {
        if (argc != 2)
            return 0;
        NsApplicationControlData* buf = (NsApplicationControlData*)malloc(sizeof(NsApplicationControlData));
        u64 outsize = getoutsize(buf);
        NacpLanguageEntry* langentry = NULL;
        if (outsize != 0) {
            if (!strcmp(argv[1], "icon")) {
                u64 i;
                for (i = 0; i < outsize - sizeof(buf->nacp); i++)
                {
                    printf("%02X", buf->icon[i]);
                }
                printf("\n");
            }
            if (!strcmp(argv[1], "version"))
            {
                char version[0x11];
                memset(version, 0, sizeof(version));
                strncpy(version, buf->nacp.display_version, sizeof(version));
                printf("%s\n", version);
            }
            if (!strcmp(argv[1], "rating"))
            {
                printf("%d\n", buf->nacp.rating_age[0]);
            }
            if (!strcmp(argv[1], "author"))
            {
                char author[0x101];
                nacpGetLanguageEntry(&buf->nacp, &langentry);
                memset(author, 0, sizeof(author));
                strncpy(author, langentry->author, sizeof(author));
                printf("%s\n", author);
            }
            if (!strcmp(argv[1], "name"))
            {
                char name[0x201];
                nacpGetLanguageEntry(&buf->nacp, &langentry);
                memset(name, 0, sizeof(name));
                strncpy(name, langentry->name, sizeof(name));
                printf("%s\n", name);
            }
        }
        free(buf);
    }
    //configure <mainLoopSleepTime or buttonClickSleepTime> <time in ms>
    if (!strcmp(argv[0], "configure")) {
        if (argc != 3)
            return 0;

        // 0.6.3: clamped; an unbounded value froze the main loop (and every later click / unlock press)
        if (!strcmp(argv[1], "mainLoopSleepTime")) {
            u64 time = parseStringToInt(argv[2]);
            mainLoopSleepTime = time > 1000 ? 1000 : time;
        }

        if (!strcmp(argv[1], "buttonClickSleepTime")) {
            u64 time = parseStringToInt(argv[2]);
            buttonClickSleepTime = time > 5000 ? 5000 : time;
        }

        if (!strcmp(argv[1], "echoCommands")) {
            u64 shouldActivate = parseStringToInt(argv[2]);
            echoCommands = shouldActivate != 0;
        }

        if (!strcmp(argv[1], "printDebugResultCodes")) {
            u64 shouldActivate = parseStringToInt(argv[2]);
            debugResultCodes = shouldActivate != 0;
        }

        if (!strcmp(argv[1], "keySleepTime")) {
            u64 keyTime = parseStringToInt(argv[2]);
            keyPressSleepTime = keyTime;
        }

        if (!strcmp(argv[1], "fingerDiameter")) {
            u32 fDiameter = (u32)parseStringToInt(argv[2]);
            fingerDiameter = fDiameter;
        }

        if (!strcmp(argv[1], "pollRate")) {
            u64 fPollRate = parseStringToInt(argv[2]);
            pollRate = fPollRate;
        }

        if (!strcmp(argv[1], "freezeRate")) {
            u64 fFreezeRate = parseStringToInt(argv[2]);
            freezeRate = fFreezeRate;
        }

        if (!strcmp(argv[1], "controllerType")) {
            detachController();
            u8 fControllerType = (u8)parseStringToInt(argv[2]);
            controllerInitializedType = fControllerType;
        }
    }

    if (!strcmp(argv[0], "getTitleID")) {
        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }
        printf("%016lX\n", meta.titleID);
    }

    if (!strcmp(argv[0], "getTitleVersion")) {
        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }
        printf("%016lX\n", meta.titleVersion);
    }

    if (!strcmp(argv[0], "getSystemLanguage")) {
        //thanks zaksa
        setInitialize();
        u64 languageCode = 0;
        SetLanguage language = SetLanguage_ENUS;
        setGetSystemLanguage(&languageCode);
        setMakeLanguage(languageCode, &language);
        printf("%d\n", language);
    }

    if (!strcmp(argv[0], "getMainNsoBase")) {
        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }
        printf("%016lX\n", meta.main_nso_base);
    }

    if (!strcmp(argv[0], "getBuildID")) {
        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }
        printf("%02x%02x%02x%02x%02x%02x%02x%02x\n", meta.buildID[0], meta.buildID[1], meta.buildID[2], meta.buildID[3], meta.buildID[4], meta.buildID[5], meta.buildID[6], meta.buildID[7]);

    }

    if (!strcmp(argv[0], "getHeapBase")) {
        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }
        printf("%016lX\n", meta.heap_base);
    }

    if (!strcmp(argv[0], "isProgramRunning")) {
        if (argc != 2)
            return 0;
        u64 programId = parseStringToInt(argv[1]);
        bool isRunning = getIsProgramOpen(programId);
        printf("%d\n", isRunning);
    }

    // nx-autodev: pixelPeek (upstream hex format) captures into the buffer reserved at start (upstream malloc()ed 0x7D000
    // per call without checking, and answered an empty line once the heap fragmented). Same capture + regular-screenshot
    // fallback as pixelPeekBin; "ERR ..." instead of an empty line on failure.
    if (!strcmp(argv[0], "pixelPeek")) {
        Result rc = 0; u64 n = g_cap_buf ? ax_capture(&rc) : 0;
        if (!n) printf("ERR pixelPeek rc=0x%x\n", (unsigned)rc);
        else { ax_hex_out((const u8*)g_cap_buf, n); printf("\n"); }
    }

    if (!strcmp(argv[0], "getVersion")) {
        printf("%s\n", VERSION_S);
    }

    // follow pointers and print absolute offset (little endian, flip it yourself if required)
    // pointer <first (main) jump> <additional jumps> !!do not add the last jump in pointerexpr here, add it yourself!!
    if (!strcmp(argv[0], "pointer"))
    {
        if (argc < 2)
            return 0;
        s64 jumps[argc - 1];
        for (int i = 1; i < argc; i++)
            jumps[i - 1] = parseStringToSignedLong(argv[i]);
        u64 solved = followMainPointer(jumps, argc - 1);
        printf("%016lX\n", solved);
    }

    // pointerAll <first (main) jump> <additional jumps> <final jump in pointerexpr> 
    // possibly redundant between the one above, one needs to go eventually. (little endian, flip it yourself if required)
    if (!strcmp(argv[0], "pointerAll"))
    {
        if (argc < 3)
            return 0;
        s64 finalJump = parseStringToSignedLong(argv[argc - 1]);
        u64 count = argc - 2;
        s64 jumps[count];
        for (int i = 1; i < argc - 1; i++)
            jumps[i - 1] = parseStringToSignedLong(argv[i]);
        u64 solved = followMainPointer(jumps, count);
        if (solved != 0)
            solved += finalJump;
        printf("%016lX\n", solved);
    }

    // pointerRelative <first (main) jump> <additional jumps> <final jump in pointerexpr> 
    // returns offset relative to heap
    if (!strcmp(argv[0], "pointerRelative"))
    {
        if (argc < 3)
            return 0;
        s64 finalJump = parseStringToSignedLong(argv[argc - 1]);
        u64 count = argc - 2;
        s64 jumps[count];
        for (int i = 1; i < argc - 1; i++)
            jumps[i - 1] = parseStringToSignedLong(argv[i]);
        u64 solved = followMainPointer(jumps, count);
        if (solved != 0)
        {
            solved += finalJump;
            MetaData meta = getMetaData();
            if (meta.main_nso_base == 0)
            {
                printf("\n");
                return 0;
            }
            solved -= meta.heap_base;
        }
        printf("%016lX\n", solved);
    }

    // pointerPeek <amount of bytes in hex or dec> <first (main) jump> <additional jumps> <final jump in pointerexpr>
    // warning: no validation
    if (!strcmp(argv[0], "pointerPeek"))
    {
        if (argc < 4)
            return 0;

        s64 finalJump = parseStringToSignedLong(argv[argc - 1]);
        u64 size = parseStringToInt(argv[1]);
        u64 count = argc - 3;
        s64 jumps[count];
        for (int i = 2; i < argc - 1; i++)
            jumps[i - 2] = parseStringToSignedLong(argv[i]);
        u64 solved = followMainPointer(jumps, count);
        solved += finalJump;
        peek(solved, size);
    }

    // pointerPeekMulti <amount of bytes in hex or dec> <first (main) jump> <additional jumps> <final jump in pointerexpr> split by asterisks (*)
    // warning: no validation
    if (!strcmp(argv[0], "pointerPeekMulti"))
    {
        if (argc < 4)
            return 0;

        // we guess a max of 40 for now
        u64 offsets[40];
        u64 sizes[40];
        u64 itemCount = 0;

        u64 currIndex = 1;
        u64 lastIndex = 1;

        while (currIndex < argc)
        {
            // count first
            char* thisArg = argv[currIndex];
            while (strcmp(thisArg, "*"))
            {
                currIndex++;
                if (currIndex < argc)
                    thisArg = argv[currIndex];
                else
                    break;
            }

            u64 thisCount = currIndex - lastIndex;

            s64 finalJump = parseStringToSignedLong(argv[currIndex - 1]);
            u64 size = parseStringToSignedLong(argv[lastIndex]);
            u64 count = thisCount - 2;
            s64 jumps[count];
            for (int i = 1; i < count + 1; i++)
                jumps[i - 1] = parseStringToSignedLong(argv[i + lastIndex]);
            u64 solved = followMainPointer(jumps, count);
            solved += finalJump;

            offsets[itemCount] = solved;
            sizes[itemCount] = size;
            itemCount++;
            currIndex++;
            lastIndex = currIndex;
        }

        peekMulti(offsets, sizes, itemCount);
    }

    // pointerPoke <data to be sent> <first (main) jump> <additional jumps> <final jump in pointerexpr>
    // warning: no validation
    if (!strcmp(argv[0], "pointerPoke"))
    {
        if (argc < 4)
            return 0;

        s64 finalJump = parseStringToSignedLong(argv[argc - 1]);
        u64 count = argc - 3;
        s64 jumps[count];
        for (int i = 2; i < argc - 1; i++)
            jumps[i - 2] = parseStringToSignedLong(argv[i]);
        u64 solved = followMainPointer(jumps, count);
        solved += finalJump;

        u64 size;
        u8* data = parseStringToByteBuffer(argv[1], &size);
        poke(solved, size, data);
        free(data);
    }

    // add to freeze map
    if (!strcmp(argv[0], "freeze"))
    {
        if (argc != 3)
            return 0;

        MetaData meta = getMetaData();
        if (meta.main_nso_base == 0)
        {
            printf("\n");
            return 0;
        }

        u64 offset = parseStringToInt(argv[1]);
        u64 size = 0;
        u8* data = parseStringToByteBuffer(argv[2], &size);
        addToFreezeMap(offset, data, size, meta.titleID);
    }

    // remove from freeze map
    if (!strcmp(argv[0], "unFreeze"))
    {
        if (argc != 2)
            return 0;

        u64 offset = parseStringToInt(argv[1]);
        removeFromFreezeMap(offset);
    }

    // get count of offsets being frozen
    if (!strcmp(argv[0], "freezeCount"))
    {
        getFreezeCount(true);
    }

    // clear all freezes
    if (!strcmp(argv[0], "freezeClear"))
    {
        clearFreezes();
        freeze_thr_state = Idle;
    }

    if (!strcmp(argv[0], "freezePause"))
        freeze_thr_state = Pause;

    if (!strcmp(argv[0], "freezeUnpause"))
        freeze_thr_state = Active;

    //touch followed by arrayof: <x in the range 0-1280> <y in the range 0-720>. Array is sequential taps, not different fingers. Functions in its own thread, but will not allow the call again while running. tapcount * pollRate * 2
    if (!strcmp(argv[0], "touch"))
    {
        if (argc < 3 || argc % 2 == 0)
            return 0;

        u32 count = (argc - 1) / 2;
        if (count > 64) { printf("ERR at most 64 points\n"); return 0; }
        HidTouchState* state = calloc(count, sizeof(HidTouchState));
        if (!state) { printf("ERR out of memory\n"); return 0; }
        u32 i, j = 0;
        for (i = 0; i < count; ++i)
        {
            state[i].diameter_x = state[i].diameter_y = fingerDiameter;
            state[i].x = (u32)parseStringToInt(argv[++j]);
            state[i].y = (u32)parseStringToInt(argv[++j]);
        }

        if (!makeTouch(state, count, pollRate * 1e+6L, false)) { free(state); AX_BUSY("touch"); }
    }

    //touchHold <x in the range 0-1280> <y in the range 0-720> <time in milliseconds (must be at least 15ms)>. Functions in its own thread, but will not allow the call again while running. pollRate + holdtime
    if (!strcmp(argv[0], "touchHold")) {
        if (argc != 4)
            return 0;

        HidTouchState* state = calloc(1, sizeof(HidTouchState));
        if (!state) { printf("ERR out of memory\n"); return 0; }
        state->diameter_x = state->diameter_y = fingerDiameter;
        state->x = (u32)parseStringToInt(argv[1]);
        state->y = (u32)parseStringToInt(argv[2]);
        u64 time = parseStringToInt(argv[3]);
        if (time > 60000) time = 60000;   // 0.6.3: at most 60 s (touchCancel ends it earlier)
        if (!makeTouch(state, 1, time * 1e+6L, false)) { free(state); AX_BUSY("touch"); }
    }

    //touchDraw followed by arrayof: <x in the range 0-1280> <y in the range 0-720>. Array is vectors of where finger moves to, then removes the finger. Functions in its own thread, but will not allow the call again while running. (vectorcount * pollRate * 2) + pollRate
    if (!strcmp(argv[0], "touchDraw"))
    {
        if (argc < 3 || argc % 2 == 0)
            return 0;

        u32 count = (argc - 1) / 2;
        if (count > 64) { printf("ERR at most 64 points\n"); return 0; }
        HidTouchState* state = calloc(count, sizeof(HidTouchState));
        if (!state) { printf("ERR out of memory\n"); return 0; }
        u32 i, j = 0;
        for (i = 0; i < count; ++i)
        {
            state[i].diameter_x = state[i].diameter_y = fingerDiameter;
            state[i].x = (u32)parseStringToInt(argv[++j]);
            state[i].y = (u32)parseStringToInt(argv[++j]);
        }

        if (!makeTouch(state, count, pollRate * 1e+6L * 2, true)) { free(state); AX_BUSY("touch"); }
    }

    if (!strcmp(argv[0], "touchCancel"))
        touchToken = 1;

    //key followed by arrayof: <HidKeyboardKey> to be pressed in sequential order
    //thank you Red (hp3721) for this functionality
    if (!strcmp(argv[0], "key"))
    {
        if (argc < 2)
            return 0;

        u64 count = argc - 1;
        HiddbgKeyboardAutoPilotState* keystates = calloc(count, sizeof(HiddbgKeyboardAutoPilotState));
        if (!keystates) { printf("ERR out of memory\n"); return 0; }
        u64 i;
        for (i = 0; i < count; i++)
        {
            u8 key = (u8)parseStringToInt(argv[i + 1]);
            if (key < 4 || key > 231)
                continue;
            keystates[i].keys[key / 64] = 1UL << (key % 64);   // 0.6.3: was 1UL << key (undefined for key > 63)
            keystates[i].modifiers = 1024UL; //numlock
        }

        if (!makeKeys(keystates, count)) { free(keystates); AX_BUSY("key"); }
    }

    //keyMod followed by arrayof: <HidKeyboardKey> <HidKeyboardModifier>(without the bitfield shift) to be pressed in sequential order
    if (!strcmp(argv[0], "keyMod"))
    {
        if (argc < 3 || argc % 2 == 0)
            return 0;

        u32 count = (argc - 1) / 2;
        HiddbgKeyboardAutoPilotState* keystates = calloc(count, sizeof(HiddbgKeyboardAutoPilotState));
        if (!keystates) { printf("ERR out of memory\n"); return 0; }
        u64 i, j = 0;
        for (i = 0; i < count; i++)
        {
            u8 key = (u8)parseStringToInt(argv[++j]);
            u8 mod = (u8)parseStringToInt(argv[++j]);   // 0.6.3: read even when the key is skipped (pairs stayed misaligned)
            if (key < 4 || key > 231)
                continue;
            keystates[i].keys[key / 64] = 1UL << (key % 64);
            keystates[i].modifiers = BIT(mod % 64);
        }

        if (!makeKeys(keystates, count)) { free(keystates); AX_BUSY("key"); }
    }

    //keyMulti followed by arrayof: <HidKeyboardKey> to be pressed at the same time.
    if (!strcmp(argv[0], "keyMulti"))
    {
        if (argc < 2)
            return 0;

        u64 count = argc - 1;
        HiddbgKeyboardAutoPilotState* keystate = calloc(1, sizeof(HiddbgKeyboardAutoPilotState));
        if (!keystate) { printf("ERR out of memory\n"); return 0; }
        u64 i;
        for (i = 0; i < count; i++)
        {
            u8 key = (u8)parseStringToInt(argv[i + 1]);
            if (key < 4 || key > 231)
                continue;
            keystate[0].keys[key / 64] |= 1UL << (key % 64);
        }

        if (!makeKeys(keystate, 1)) { free(keystate); AX_BUSY("key"); }
    }

    //turns off the screen (display)
    if (!strcmp(argv[0], "screenOff"))
    {
        ViDisplay temp_display;
        Result rc = viOpenDisplay("Internal", &temp_display);
        if (R_FAILED(rc))
            rc = viOpenDefaultDisplay(&temp_display);
        if (R_SUCCEEDED(rc))
        {
            rc = viSetDisplayPowerState(&temp_display, ViPowerState_NotScanning); // not scanning keeps the screen on but does not push new pixels to the display. Battery save is non-negligible and should be used where possible
            svcSleepThread(1e+6l);
            viCloseDisplay(&temp_display);

            rc = lblInitialize();
            if (R_FAILED(rc))
                fatalThrow(rc);
            lblSwitchBacklightOff(1ul);
            lblExit();
        }
    }

    //turns on the screen (display)
    if (!strcmp(argv[0], "screenOn"))
    {
        ViDisplay temp_display;
        Result rc = viOpenDisplay("Internal", &temp_display);
        if (R_FAILED(rc))
            rc = viOpenDefaultDisplay(&temp_display);
        if (R_SUCCEEDED(rc))
        {
            rc = viSetDisplayPowerState(&temp_display, ViPowerState_On);
            svcSleepThread(1e+6l);
            viCloseDisplay(&temp_display);

            rc = lblInitialize();
            if (R_FAILED(rc))
                fatalThrow(rc);
            lblSwitchBacklightOn(1ul);
            lblExit();
        }
    }

    if (!strcmp(argv[0], "charge"))
    {
        u32 charge;
        Result rc = psmInitialize();
        if (R_FAILED(rc))
            fatalThrow(rc);
        psmGetBatteryChargePercentage(&charge);
        printf("%d\n", charge);
        psmExit();
    }

    if (!strcmp(argv[0], "fdCount"))
    {
        printf("%d\n", fd_count);
    }

    return 0;
}

void add_to_pfds(struct pollfd* pfds[], int newfd, int* fd_count, int* fd_size)
{
    if (*fd_count == *fd_size) {
        *fd_size *= 2;

        *pfds = realloc(*pfds, sizeof(**pfds) * (*fd_size));
    }

    (*pfds)[*fd_count].fd = newfd;
    (*pfds)[*fd_count].events = POLLIN;
    (*pfds)[*fd_count].revents = 0;   // 0.6.3: the slot kept the previous client's revents (a new client was dropped at once)

    (*fd_count)++;
}

void del_from_pfds(struct pollfd pfds[], int i, int* fd_count)
{
    pfds[i] = pfds[*fd_count - 1];

    (*fd_count)--;
}

// 0.3.3: one place that closes a client (shutdown first: stdout may still hold a dup of the socket)
static void drop_client(struct pollfd* pfds, int i, int* fdc)
{
    int fd = pfds[i].fd;
    shutdown(fd, SHUT_RDWR); close(fd);
    ax_cli_gone(fd);
    del_from_pfds(pfds, i, fdc);
}
static void drop_client_abort(struct pollfd* pfds, int i, int* fdc)   // 0.3.3: cap / idle drop: RST frees the bsd socket at once (a graceful close keeps it busy and resets the next connects in a burst)
{
    struct linger lg = { 1, 0 };
    setsockopt(pfds[i].fd, SOL_SOCKET, SO_LINGER, &lg, sizeof lg);
    int fd = pfds[i].fd; close(fd);
    ax_cli_gone(fd);
    del_from_pfds(pfds, i, fdc);
}
static int pfd_index(struct pollfd* pfds, int fdc, int fd) { for (int j = 1; j < fdc; j++) if (pfds[j].fd == fd) return j; return -1; }

int main()
{
    char* linebuf = malloc(sizeof(char) * MAX_LINE_LENGTH);

    int c = sizeof(struct sockaddr_in);
    struct sockaddr_in client;

    struct pollfd* pfds = malloc(sizeof * pfds * fd_size);

    int listenfd = setupServerSocket();
    pfds[0].fd = listenfd;
    pfds[0].events = POLLIN;
    fd_count = 1;

    int newfd;

    Result rc;
    int fr_count = 0;

    initFreezes();

    g_cap_buf = (char*)malloc(CAP_SIZE);   // first big allocation of the process: the largest contiguous block is still intact
    ax_security_init();   // 0.3.3: auth token + allow_memory flag (SD)
    // freeze thread (0.3.3: only when memory commands are allowed; saves its 32 KB stack otherwise)
    mutexInit(&freezeMutex);
    rc = ax_mem_allowed ? threadCreate(&freezeThread, sub_freeze, (void*)&freeze_thr_state, NULL, THREAD_SIZE, 0x2C, -2) : -1;
    if (R_SUCCEEDED(rc))
        rc = threadStart(&freezeThread);

    ueventCreate(&ax_touch_ev, true); ueventCreate(&ax_key_ev, true); ueventCreate(&ax_click_ev, true);   // 0.6.6, before any worker
    // touch thread
    mutexInit(&touchMutex);
    rc = threadCreate(&touchThread, sub_touch, (void*)&currentTouchEvent, NULL, THREAD_SIZE, 0x2C, -2);
    if (R_SUCCEEDED(rc))
        rc = threadStart(&touchThread);

    ax_wd_start();   // 0.6.0: unblocks a command that made no progress for 45 s

    // key and click sequence threads: created on first use (ax_need_thread)
    mutexInit(&keyMutex);
    mutexInit(&clickMutex);

    flashLed();

    ax_unlock_begin();   // no-op unless sdmc:/config/nx-autodev/unlock_once exists; steps run from the loop below
    u64 last_reap = armGetSystemTick();

    while (true)
    {
        // 0.6.6: the timeout only drives periodic work that is due: boot unlock steps (250 ms), the launch counter (1 s
        // without an application, 5 s while one runs) and idle reaping (only with clients). A command wakes poll at once.
        poll(pfds, fd_count, ax_un.active ? 250 : (fd_count <= 1 && ax_last_apid) ? 5000 : 1000);
        ax_wakes++;
        mutexLock(&freezeMutex);
        for (int i = 0; i < fd_count; i++)
        {
            if (pfds[i].fd != listenfd && (pfds[i].revents & (POLLHUP | POLLERR | POLLNVAL)) && !(pfds[i].revents & POLLIN))
            {   // 0.3.2: hung-up / errored client without data: drop it (only POLLIN was handled before)
                drop_client(pfds, i, &fd_count);
                continue;
            }
            if (pfds[i].revents & POLLIN)
            {
                if (pfds[i].fd == listenfd)
                {
                    newfd = accept(listenfd, (struct sockaddr*)&client, (socklen_t*)&c);
                    if (newfd != -1)
                    {
                        // nx-autodev: one stalled / half-open client must not block every other client (a partial command line is read with a timeout)
                        { struct timeval rv, sv; rv.tv_sec = 5; rv.tv_usec = 0; sv.tv_sec = 20; sv.tv_usec = 0;   /* recv 5 s; send 20 s (a 500 KB hex screenshot reply over Wi-Fi takes seconds) */
                          setsockopt(newfd, SOL_SOCKET, SO_RCVTIMEO, &rv, sizeof rv); setsockopt(newfd, SOL_SOCKET, SO_SNDTIMEO, &sv, sizeof sv); }
                        { int one = 1; setsockopt(newfd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one); }   // 0.3.3: small replies leave at once
                        add_to_pfds(&pfds, newfd, &fd_count, &fd_size);
                        ax_cli_add(newfd);
                        if (ax_cli_count() > AX_MAXCLI) {   // client cap (0.6.3: with a token, unauthenticated clients go first)
                            int vfd = ax_cli_victim(newfd);
                            if (vfd == newfd) {   // 0.8.5: everyone is active: tell the newcomer instead of resetting anyone
                                char bz[64]; int bn = snprintf(bz, sizeof bz, "ERR busy: %d clients active, retry\n", AX_MAXCLI);
                                send(newfd, bz, bn, 0);
                                { int jn = pfd_index(pfds, fd_count, newfd); if (jn > 0) drop_client(pfds, jn, &fd_count); }
                            } else {
                                int j = pfd_index(pfds, fd_count, vfd);
                                if (j > 0) drop_client_abort(pfds, j, &fd_count);
                            }
                        }
                    }
                    else if (ax_cli_count() > 0) {   // 0.3.3: out of sockets: make room instead of resetting the listener
                        int j = pfd_index(pfds, fd_count, ax_cli_victim(-1));
                        if (j > 0) drop_client_abort(pfds, j, &fd_count);
                        else svcSleepThread(100000000ll);   // nobody may be dropped: don't spin on the listener
                    }
                    else {
                        svcSleepThread(1e+9L);
                        close(listenfd);
                        listenfd = setupServerSocket();
                        pfds[0].fd = listenfd;
                        pfds[0].events = POLLIN;
                        break;
                    }
                }
                else
                {
                    // nx-autodev 0.5.1: command lines are read with MSG_PEEK + one exact recv (upstream: one recv per byte),
                    // and every complete line already in the socket buffer is handled in this wake (up to 32). Only the line
                    // itself is consumed, so a filePut payload stays in the socket for the command. A line split across TCP
                    // segments falls back to byte reads with the 5 s receive timeout.
                    int fd = pfds[i].fd;
                    for (int nl_count = 0; nl_count < 32; nl_count++) {
                        ssize_t pk = recv(fd, linebuf, MAX_LINE_LENGTH - 1, MSG_PEEK | (nl_count ? MSG_DONTWAIT : 0));
                        if (pk <= 0) { if (!nl_count) drop_client(pfds, i, &fd_count); break; }
                        char* nl = memchr(linebuf, '\n', (size_t)pk);
                        int len = 0;
                        if (nl) {
                            len = (int)(nl - linebuf) + 1;
                            if (!ax_recv_exact(fd, (u8*)linebuf, (u64)len)) { drop_client(pfds, i, &fd_count); break; }
                        } else {
                            if (nl_count) break;   // partial next line: the next poll wake reads it
                            if (!ax_recv_exact(fd, (u8*)linebuf, (u64)pk)) { drop_client(pfds, i, &fd_count); break; }
                            len = (int)pk;
                            u64 t_line = armGetSystemTick();   // 0.6.3: the rest of the line within 5 s in total (a byte
                            while (linebuf[len - 1] != '\n') {   // every 4.9 s used to hold the loop for hours)
                                if (len >= MAX_LINE_LENGTH - 1 || ax_ms(t_line) > 5000 || recv(fd, &linebuf[len], 1, 0) <= 0) { len = -1; break; }   // overlong line / timeout -> drop
                                len++;
                            }
                            if (len < 0) { drop_client(pfds, i, &fd_count); break; }
                        }
                        linebuf[len - 1] = 0;

                        fflush(stdout);
                        dup2(fd, STDOUT_FILENO);

                        g_client_fd = fd;   // filePut reads its payload from the client socket
                        { AxCli* cl = ax_cli_get(fd); if (cl && (cl->authed || !ax_token_len)) ax_cli_touch(fd); }   // 0.6.3: unauthenticated lines don't count as activity
                        ax_wd_begin(fd);
                        parseArgs(linebuf, &argmain);
                        fflush(stdout);   // reply now, not when the next line arrives
                        ax_wd_end();

                        if (echoCommands) {
                            printf("%s\n", linebuf);
                        }
                        if (g_detach_client) {   // 0.8.0: audioStream handed this socket to its sender thread
                            g_detach_client = 0;
                            fflush(stdout); dup2(listenfd, STDOUT_FILENO);   // 0.8.4: park stdout on the listener (writes fail harmlessly). 0.8.0-0.8.3 closed fd 1: the next accept() got fd 1 and this detach then closed that client's own audio socket (2nd stream per boot died: OLED 2026-12-16)
                            ax_cli_gone(fd);
                            del_from_pfds(pfds, i, &fd_count);
                            break;
                        }
                        if (g_drop_client) {   // framing error (e.g. filePut payload not consumed): never parse payload bytes as commands
                            g_drop_client = 0;
                            fflush(stdout);
                            drop_client(pfds, i, &fd_count);
                            break;
                        }
                        if (i >= fd_count || pfds[i].fd != fd) break;   // the command dropped / replaced this client (client cap)
                    }
                }
            }
        }
        fr_count = getFreezeCount(false);
        if (fr_count == 0)
            freeze_thr_state = Idle;
        mutexUnlock(&freezeMutex);
        ax_unlock_step();   // 0.3.3: at most one capture + press every 2 s while the boot unlock is active
        ax_launch_poll(); ax_led_tick(); ax_sd_idle();   // 0.5.0: application launch counter (one pm:dmnt query per second); 0.6.8: HOME LED state
        if (fd_count > 1 && armTicksToNs(armGetSystemTick() - last_reap) > 5000000000ull) {   // drop clients idle for 10 min (0.6.3: unauthenticated ones after 10 s when a token is set)
            last_reap = armGetSystemTick();
            for (int j = fd_count - 1; j >= 1; j--) {
                AxCli* cl = ax_cli_get(pfds[j].fd); if (!cl) continue;
                u64 idle = armTicksToNs(armGetSystemTick() - cl->last) / 1000000ull;
                if (idle > AX_IDLE_MS || (ax_token_len && !cl->authed && idle > 10000)) drop_client_abort(pfds, j, &fd_count);
            }
        }
        if (mainLoopSleepTime)
            svcSleepThread(mainLoopSleepTime * 1e+6L);
    }

    if (R_SUCCEEDED(rc))
    {
        freeze_thr_state = Exit;
        threadWaitForExit(&freezeThread);
        threadClose(&freezeThread);
        currentTouchEvent.state = 3;
        threadWaitForExit(&touchThread);
        threadClose(&touchThread);
        currentKeyEvent.state = 3;
        if (ax_key_thr) { threadWaitForExit(&keyboardThread); threadClose(&keyboardThread); }
        clickThreadState = 1;
        if (ax_click_thr) threadWaitForExit(&clickThread);
    }

    clearFreezes();
    freeFreezes();

    return 0;
}

void sub_freeze(void* arg)
{
    u64 heap_base;
    u64 tid_now = 0;
    u64 pid = 0;
    bool wait_su = false;
    int freezecount = 0;

IDLE:while (freezecount == 0)
{
    if (*(FreezeThreadState*)arg == Exit)
        break;

    // do nothing
    svcSleepThread(1e+9L);
    freezecount = getFreezeCount(false);
}

while (1)
{
    if (*(FreezeThreadState*)arg == Exit)
        break;

    if (*(FreezeThreadState*)arg == Idle) // no freeze
    {
        mutexLock(&freezeMutex);
        freeze_thr_state = Active;
        mutexUnlock(&freezeMutex); // stupid but it works so is it really stupid? (yes)
        freezecount = 0;
        wait_su = false;
        goto IDLE;
    }
    else if (*(FreezeThreadState*)arg == Pause)
    {
        svcSleepThread(1e+8L); //1s
        continue;
    }

    mutexLock(&freezeMutex);
    attach();
    heap_base = getHeapBase(debughandle);
    pmdmntGetApplicationProcessId(&pid);
    tid_now = getTitleId(pid);
    detach();

    // don't freeze on startup of new tid to remove any chance of save corruption
    if (tid_now == 0)
    {
        mutexUnlock(&freezeMutex);
        svcSleepThread(1e+10L);
        wait_su = true;
        continue;
    }

    if (wait_su)
    {
        mutexUnlock(&freezeMutex);
        svcSleepThread(3e+10L);
        wait_su = false;
        mutexLock(&freezeMutex);
    }

    if (heap_base > 0)
    {
        attach();
        for (int j = 0; j < FREEZE_DIC_LENGTH; j++)
        {
            if (freezes[j].state == 1 && freezes[j].titleId == tid_now)
            {
                writeMem(heap_base + freezes[j].address, freezes[j].size, freezes[j].vData);
            }
        }
        detach();
    }

    mutexUnlock(&freezeMutex);
    svcSleepThread(freezeRate * 1e+6L);
    tid_now = 0;
    pid = 0;
}
}

void sub_touch(void* arg)
{
    while (1)
    {
        TouchData* touchPtr = (TouchData*)arg;
        if (touchPtr->state != 1 && touchPtr->state != 3)
            waitSingle(waiterForUEvent(&ax_touch_ev), UINT64_MAX);   // 0.6.6: sleep until makeTouch signals (was a 1 ms poll)
        ax_wakes++;
        if (touchPtr->state == 1)
        {
            mutexLock(&touchMutex); // don't allow any more assignments to the touch var (will lock the main thread)
            touch(touchPtr->states, touchPtr->sequentialCount, touchPtr->holdTime, touchPtr->hold, &touchToken);
            free(touchPtr->states);
            touchToken = 0;
            touchPtr->state = 0;
            mutexUnlock(&touchMutex);
        }

        if (touchPtr->state == 3)
            break;
    }
}

void sub_key(void* arg)
{
    while (1)
    {
        KeyData* keyPtr = (KeyData*)arg;
        if (keyPtr->state != 1 && keyPtr->state != 3)
            waitSingle(waiterForUEvent(&ax_key_ev), UINT64_MAX);   // 0.6.6: event instead of a 1 ms poll
        ax_wakes++;
        if (keyPtr->state == 1)
        {
            mutexLock(&keyMutex);
            key(keyPtr->states, keyPtr->sequentialCount);
            free(keyPtr->states);
            keyPtr->state = 0;
            mutexUnlock(&keyMutex);
        }

        if (keyPtr->state == 3)
            break;
    }
}

void sub_click(void* arg)
{
    while (1)
    {
        if (clickThreadState == 1)
            break;
        if (currentClick == NULL)
            waitSingle(waiterForUEvent(&ax_click_ev), UINT64_MAX);   // 0.6.6: event instead of a 1 ms poll
        ax_wakes++;

        if (currentClick != NULL)
        {
            mutexLock(&clickMutex);
            clickSequence(currentClick, &clickToken);
            free(currentClick); currentClick = NULL;
            mutexUnlock(&clickMutex);
            // 0.3.3: to the client that sent clickSeq. 0.6.3: under freezeMutex, which the main loop holds while it serves
            // clients, so "done" can't land inside another reply or go to a closed / reused socket.
            mutexLock(&freezeMutex);
            if (g_click_fd >= 0) send(g_click_fd, "done\n", 5, MSG_DONTWAIT);
            mutexUnlock(&freezeMutex);
            clickToken = 0;
        }
    }
}
