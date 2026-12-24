#include <stddef.h>
// autodev_ext.h - nx-autodev commands. Included by main.c after g_cap_buf / CAP_SIZE.
// stdout is the client socket (main loop dup2()s it); binary replies use fwrite. g_client_fd is set by the main loop
// before every command (needed by filePut to read the payload).
//
// Screen (capture = the same debug JPEG capture as pixelPeek, decoded DC-only by dcgrid.h into 160x90 block colours):
//   pixelPeekBin                 -> "JPG <n>\n" + n JPEG bytes                                   | "ERR ..."
//   screenGrid [W H]             -> "GRID W H\n" + W*H*3 RGB bytes (box average of the 160x90 grid; default 160 90)
//   pixelAt x y [x y ...]        -> "RRGGBB ..." colour of the 8x8 block containing each point (max 32 points)
//   screenHash                   -> "HASH <16 hex>" 64-bit difference hash (9x8 grey), compare with Hamming distance
//   screenTiming                 -> "TIMING capture_us=.. decode_us=.. jpeg=.. rc=.."  (last grid capture)
// System:
//   sysinfo                      -> one line key=value: fw, ams, hw, uptime, battery, charger, perf (0 handheld / 1 docked),
//                                   temp_mc (internal, milli-C), heap_free, heap_used, title
// SD card (paths relative to sdmc:/, no "..", no leading "/"; %XX escapes allowed, e.g. a space as %20 and '%' as %25;
// replies print names decoded):
//   fileList <dir>               -> "F <size> <name>" / "D - <name>" lines, then "END <count>"   | "ERR ..."
//   fileGet <path> [off=B] [max=N] -> "FILE <n> size=<total>\n" + n bytes (0.6.0: off / max read a part)                                      | "ERR ..."
//   filePut <path> <size> [force]-> the client sends <size> raw bytes right after the line; written to <path>.tmp, then
//                                   renamed over <path>.  -> "OK <size> total_us=.. rx_us=.. wait_us=.. wr_us=.. alloc_us=.. thread=0|1"
//                                   (direct fs writes; recv and SD write overlap on two buffer halves; the old file is swapped
//                                   via <path>.bak). Size up to 1 TiB. A malformed size, a bad or protected path (answered
//                                   before the payload) or an incomplete payload closes the connection.
//   fileHash <path> [<path> ...] -> "<sha256 hex|-> <size|-1> <path>" per path, then "END <n> us=<t>"
//   fileDel <path> [force]       -> "OK" (file) | "OK dir" (empty folder, 0.5.2) | "ERR ..."
//   Writes / deletes under atmosphere/, bootloader/, Nintendo/, emummc/, config/nx-autodev/ and of payload.bin,
//   boot.dat, boot.ini, exosphere.ini, hbmenu.nro need "force"; reads / listings of Nintendo/, emummc/, backup/ and
//   config/nx-autodev/ too (fileGet <path> force, fileList <dir> force).
// 0.3.3:
//   screenClass                  -> "CLASS black|start|home|dialog|picker|lock3|other tile=<n|-1>" (theme-independent, light + dark)
//   launchTile <0-5> [R|none]    -> "OK pid=.. title=.. ms=.. override=0|1": HOME tile verified on the console, R held + A
//                                   (title override -> hbmenu in application mode); refuses without input otherwise
//   auth <token>                 -> "OK" (required first when sdmc:/config/nx-autodev/token exists)
//   rebootCaps                   -> also reports kit=<version> auth=0|1 memory=0|1
// 0.5.0 (run on core 3, no capture):
//   perfStat                     -> "PERF cpu_hz= gpu_hz= emc_hz= soc_mc= pcb_mc= battery= charger= batt_ma= batt_avg_ma= batt_mv=
//                                   fuel_gauge=0|1 perf= launches= title= uptime= us=" (batt_ma < 0 = discharging)
//   sysCheck                     -> "CHECK sleep_handheld= sleep_console= screen_lock= theme= sd_free= sd_total= launches= uptime="
// 0.6.1: resStat -> "RES sys_<mem|threads|events|tmem|sessions>=cur/limit applet_...=cur launches=n"
// 0.6.0:
//   setSleep <h> <c>             -> "OK sleep_handheld=old->new sleep_console=old->new" (plans 0-5, 5 = Never, -1 = keep)
//   fileGet off= / max=, sysinfo watchdog=<n> (commands unblocked by the watchdog)
//   netTest <ip> <port> [word]   -> the console connects to <ip>:<port> and sends "nx-autodev netTest <word>"; "OK connected ms=.." | "ERR .."
//   inputState                   -> "INPUT buttons=0x.. seen=0x.. lx= ly= rx= ry=" (physical controllers OR-ed; seen = every
//                                   button in hid's sample history since the previous inputState; for macro recording)
//   sysinfo also reports launches= (application launches since boot)
//   Memory peek/poke/pointer/freeze commands answer "ERR memory commands disabled" unless
//   sdmc:/config/nx-autodev/allow_memory exists. Max 3 clients (a 4th connection drops the least recently active one),
//   idle clients are dropped after 10 min, a client that held buttons releases them when it disconnects.
// 0.8.0:
//   audioStream <s 1-600> [core=0-3] [prio=44-63] [force]
//                                -> "AUDIO rate=48000 ch=2 bits=16 seconds=<s> core=<c> begun=new|boot\n", then chunks
//                                   (u32 LE length + PCM s16 stereo bytes), a zero length, then
//                                   "AUDIO END bytes= pkts= frames= drops= ts0= ts1= rc= stuck=0|1"     | "ERR ..."
//                                   The running title's final mix from grc:d (game recording feed). Off unless called.
#ifndef AUTODEV_EXT_H
#define AUTODEV_EXT_H
#include <switch.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <malloc.h>
#include <dirent.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <fcntl.h>
#include "dcgrid.h"

static int g_client_fd = -1;
static int g_drop_client;   // set by a command on a framing error; the main loop closes the client after the reply
#define AX_GW 160
#define AX_GH 90
static uint8_t ax_grid[AX_GW * AX_GH * 3];
static int ax_gw, ax_gh;
static u64 ax_t_cap, ax_t_dec, ax_jpeg; static int ax_rc;

static u64 ax_us(u64 t0) { return armTicksToNs(armGetSystemTick() - t0) / 1000ull; }

// capture into g_cap_buf; returns JPEG size or 0
static u64 ax_capture(Result* out_rc) {
    u64 out = 0;
    Result rc = capsscCaptureForDebug(g_cap_buf, CAP_SIZE, &out);
    if (R_FAILED(rc) || !out) { out = 0; rc = capsscCaptureJpegScreenShot(&out, g_cap_buf, CAP_SIZE, ViLayerStack_Screenshot, 2000000000ll); }
    if (out_rc) *out_rc = rc;
    return R_SUCCEEDED(rc) ? out : 0;
}

// capture + DC decode into ax_grid; 0 = ok
static int ax_grab(void) {
    if (!g_cap_buf) { ax_rc = -100; return -1; }
    u64 t0 = armGetSystemTick(); Result rc = 0;
    u64 n = ax_capture(&rc);
    ax_t_cap = ax_us(t0); ax_jpeg = n;
    if (!n) { ax_rc = (int)rc; return -1; }
    u64 t1 = armGetSystemTick();
    ax_rc = dcgrid_decode((const uint8_t*)g_cap_buf, (size_t)n, ax_grid, AX_GW, AX_GH, &ax_gw, &ax_gh);
    ax_t_dec = ax_us(t1);
    return ax_rc ? -1 : 0;
}

static void ax_hex_out(const u8* p, u64 n) {   // fast hex writer (upstream pixelPeek format): 4 KB chunks instead of one printf per byte
    static const char hx[] = "0123456789ABCDEF";
    char out[4096];
    while (n) {
        u64 k = n > sizeof out / 2 ? sizeof out / 2 : n;
        for (u64 i = 0; i < k; i++) { out[2 * i] = hx[p[i] >> 4]; out[2 * i + 1] = hx[p[i] & 15]; }
        fwrite(out, 1, (size_t)(2 * k), stdout);
        p += k; n -= k;
    }
}

// ---- SD helpers
static int ax_sd_ok; static u64 ax_sd_last;
static int ax_sd(void) {   // mounted on demand; ax_sd_idle() closes the fs session again
    if (!ax_sd_ok && R_SUCCEEDED(fsInitialize())) { if (R_SUCCEEDED(fsdevMountSdmc())) ax_sd_ok = 1; else fsExit(); }
    ax_sd_last = armGetSystemTick();
    return ax_sd_ok;
}
// 0.5.1: paths in file commands may carry %XX escapes (space = %20, '%' = %25), decoded in place; 0 = invalid escape or
// a control character after decoding.
static int ax_unesc(char* s) {
    char* o = s;
    for (const char* i = s; *i; i++) {
        int c = (unsigned char)*i;
        if (c == '%') {
            int v = 0;
            for (int k = 1; k <= 2; k++) {
                char h = i[k]; v <<= 4;
                if (h >= '0' && h <= '9') v |= h - '0'; else if (h >= 'a' && h <= 'f') v |= h - 'a' + 10;
                else if (h >= 'A' && h <= 'F') v |= h - 'A' + 10; else return 0;
            }
            c = v; i += 2;
        }
        if (c < 32 || c == 127) return 0;
        *o++ = (char)c;
    }
    *o = 0;
    return 1;
}
static int ax_path(char* rel, char* out, size_t sz) {   // 1 = ok; decodes %XX escapes in rel first
    if (!rel || !ax_unesc(rel)) return 0;
    if (!rel || !rel[0] || rel[0] == '/' || strstr(rel, "..") || strchr(rel, '\\') || strchr(rel, ':')) return 0;
    size_t n = strlen(rel);
    if (n + 16 > FS_MAX_PATH || n + 7 > sz) return 0;   // room for "sdmc:/" and ".tmp" / ".bak" (no silent truncation)
    for (const char* s = rel; *s; ) {   // 0.3.2: no empty or "." components ("a//b", "./atmosphere" bypassed the protected check)
        const char* e = strchr(s, '/'); size_t k = e ? (size_t)(e - s) : strlen(s);
        if (k == 0 ? e != NULL : (k == 1 && s[0] == '.')) return 0;
        if (k && (s[k - 1] == '.' || s[k - 1] == ' ')) return 0;   // 0.6.3: FAT drops trailing dots / spaces ("atmosphere./x")
        s += k + (e ? 1 : 0);
    }
    snprintf(out, sz, "sdmc:/%s", rel);
    return 1;
}
static int ax_match(const char* rel, const char* const* list, unsigned n) {   // folder prefixes end in '/', others match exactly
    for (unsigned i = 0; i < n; i++) {
        size_t k = strlen(list[i]);
        if (list[i][k - 1] == '/') { if (!strncasecmp(rel, list[i], k) || (strlen(rel) == k - 1 && !strncasecmp(rel, list[i], k - 1))) return 1; }
        else if (!strcasecmp(rel, list[i])) return 1;
    }
    return 0;
}
// 0.6.3: a top-level name with '~' may be a FAT 8.3 alias of a protected name (ATMOSP~1, BOOTLO~1, EXOSPH~1.INI)
static int ax_tilde_root(const char* rel) { const char* e = strchr(rel, '/'); size_t k = e ? (size_t)(e - rel) : strlen(rel); return memchr(rel, '~', k) != NULL; }
// writes / deletes need "force": boot chain, system folders, and the kit's own config (token)
static int ax_protected(const char* rel) {
    static const char* const p[] = { "atmosphere/", "bootloader/", "nintendo/", "emummc/", "config/nx-autodev/",
                                     "payload.bin", "boot.dat", "boot.ini", "exosphere.ini", "hbmenu.nro" };
    return ax_tilde_root(rel) || ax_match(rel, p, sizeof p / sizeof p[0]);
}
// reads / listings need "force": console-unique data (NAND/key backups, save data, emuMMC) and the auth token
static int ax_read_protected(const char* rel) {
    static const char* const p[] = { "nintendo/", "emummc/", "backup/", "config/nx-autodev/" };
    return ax_tilde_root(rel) || ax_match(rel, p, sizeof p / sizeof p[0]);
}
static int ax_has_force(int argc, char** argv, int from) { for (int i = from; i < argc; i++) if (!strcmp(argv[i], "force")) return 1; return 0; }

// ---- 0.6.0 watchdog: a low-priority thread that shuts down the running command's client socket when the command made
// no progress for 45 s. A blocked send/recv then returns, the command aborts and the main loop serves clients again
// (the failure mode of 0.5.0's fileGet). Progress = any socket or SD chunk inside a command (ax_wd_tick).
// The bsd service has a session pool (libnx num_bsd_sessions), so shutdown() is not queued behind the blocked call.
static volatile u64 ax_wd_last;
static volatile int ax_wd_fd = -1;
static volatile u32 ax_wd_fired, ax_wd_gen;
static inline void ax_wd_tick(void) { ax_wd_last = armGetSystemTick(); }
static UEvent ax_wd_ev;   // 0.6.6: the watchdog sleeps on this between commands (was a 5 s tick for the whole uptime)
static inline void ax_wd_begin(int fd) { ax_wd_tick(); ax_wd_gen++; ax_wd_fd = fd; ueventSignal(&ax_wd_ev); }
static inline void ax_wd_end(void) { ax_wd_fd = -1; }
static u8 ax_wd_stack[0x2000] __attribute__((aligned(0x1000)));
static void ax_wd_thread(void* a) {
    (void)a;
    for (;;) {
        if (ax_wd_fd < 0) { waitSingle(waiterForUEvent(&ax_wd_ev), UINT64_MAX); ax_wakes++; continue; }   // idle: no ticks
        svcSleepThread(5000000000ll);
        ax_wakes++;
        u32 gen = ax_wd_gen; int fd = ax_wd_fd;
        if (fd >= 0 && armTicksToNs(armGetSystemTick() - ax_wd_last) > 45000000000ull
            && gen == ax_wd_gen && fd == ax_wd_fd) {   // 0.6.3: still the same command (not a reused fd of a later one)
            shutdown(fd, SHUT_RDWR); ax_wd_fired++; ax_wd_tick();
        }
    }
}
static void ax_wd_start(void) {
    static Thread t;
    ueventCreate(&ax_wd_ev, true);
    if (R_SUCCEEDED(threadCreate(&t, ax_wd_thread, NULL, ax_wd_stack, sizeof ax_wd_stack, 0x3B, -2))) threadStart(&t);
}

static int ax_recv_exact(int fd, u8* dst, u64 n) {
    u64 got = 0;
    while (got < n) { ssize_t r = recv(fd, dst + got, (size_t)(n - got), 0); if (r <= 0) return 0; got += (u64)r; ax_wd_tick(); }
    return 1;
}
// 0.6.3: filePut payload. Like ax_recv_exact, plus a minimum rate: < 64 KB within a 10 s window drops the client
// (one byte every few seconds reset both the 5 s receive timeout and the watchdog and held the main loop for good).
static int ax_recv_rate(int fd, u8* dst, u64 n, u64* win_t, u64* win_b) {
    u64 got = 0;
    while (got < n) {
        ssize_t r = recv(fd, dst + got, (size_t)(n - got), 0); if (r <= 0) return 0;
        got += (u64)r; *win_b += (u64)r; ax_wd_tick();
        if (armTicksToNs(armGetSystemTick() - *win_t) > 10000000000ull) { if (*win_b < 0x10000) return 0; *win_t = armGetSystemTick(); *win_b = 0; }
    }
    return 1;
}
// 0.5.1: bulk send that can never wedge the main loop. A single blocking send() of more than the socket's TX buffer
// (libnx default max 256 KB) could block forever inside bsd (fileGet stalled after 1-5 chunks of 500 KB on both consoles,
// SO_SNDTIMEO did not fire, every later client was reset). Sends go out in 32 KB non-blocking pieces, each after
// poll(POLLOUT); 15 s without progress (client gone / stalled) -> 0.
static int ax_send_all(int fd, const u8* src, u64 n) {
    u64 sent = 0;
    while (sent < n) {
        struct pollfd pf = { .fd = fd, .events = POLLOUT, .revents = 0 };
        int pr = poll(&pf, 1, 15000);
        if (pr <= 0 || (pf.revents & (POLLERR | POLLHUP | POLLNVAL))) return 0;
        size_t want = (size_t)(n - sent) > 0x8000 ? 0x8000 : (size_t)(n - sent);
        ssize_t r = send(fd, src + sent, want, MSG_DONTWAIT);
        if (r > 0) { sent += (u64)r; ax_wd_tick(); }
        else if (r < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) continue;
        else return 0;
    }
    return 1;
}

// ---- direct fs helpers (sdmc device filesystem; paths "/rel")
static FsFileSystem* ax_fs(void) { return ax_sd() ? fsdevGetDeviceFileSystem("sdmc") : NULL; }
static void ax_fspath(const char* sdmc_path, char* out) { memset(out, 0, FS_MAX_PATH); snprintf(out, FS_MAX_PATH, "%s", sdmc_path + 5); }   // "sdmc:/x" -> "/x"
// 0.3.2: replace fsp by fsp_tmp without a window where neither exists: fsp -> fsp.bak, tmp -> fsp, delete .bak;
// on failure the old file is renamed back. (0.3.0: delete + rename; a failure in between lost e.g. exefs.nsp.)
static int ax_replace(FsFileSystem* fs, const char* fsp_tmp, const char* fsp) {
    char bak[FS_MAX_PATH]; memset(bak, 0, sizeof bak); snprintf(bak, sizeof bak, "%s.bak", fsp);
    FsDirEntryType t; int had = R_SUCCEEDED(fsFsGetEntryType(fs, fsp, &t)) && t == FsDirEntryType_File;
    if (had) fsFsDeleteFile(fs, bak);   // a stale .bak from an interrupted replace
    if (had && R_FAILED(fsFsRenameFile(fs, fsp, bak))) { fsFsDeleteFile(fs, fsp_tmp); return -1; }
    if (R_FAILED(fsFsRenameFile(fs, fsp_tmp, fsp))) { if (had) fsFsRenameFile(fs, bak, fsp); fsFsDeleteFile(fs, fsp_tmp); return -1; }
    if (had) fsFsDeleteFile(fs, bak);
    return 0;
}

// ---- upload writer thread: g_cap_buf is split in two halves; the main thread recv()s into one while this thread
// writes the other to the SD card (fsFileWrite), so TCP keeps flowing during SD writes.
typedef struct { u64 off; u32 len; u8* buf; } AxSlot;
static AxSlot ax_slot[2];
static Semaphore ax_sfree, ax_sfull;
static FsFile ax_wf;
static volatile int ax_wfail;
static u64 ax_wr_ticks;
static u8 ax_wstack[0x4000] __attribute__((aligned(0x1000)));   // static stack: no heap use (free heap is ~40 KB)
static u64 ax_wsize, ax_wtotal;   // reserved file size / final size
static int ax_wwrite(u64 off, const u8* buf, u32 len) {   // reserve ahead in 4 MB steps (one step ~30 ms fits in one 256 KB recv slot), then write; 0 = ok
    if (off + len > ax_wsize) {
        u64 ns = ax_wsize + (4ull << 20); if (ns < off + len) ns = off + len; if (ns > ax_wtotal) ns = ax_wtotal;
        if (R_FAILED(fsFileSetSize(&ax_wf, (s64)ns))) return -1;
        ax_wsize = ns;
    }
    return R_FAILED(fsFileWrite(&ax_wf, off, buf, len, FsWriteOption_None)) ? -1 : 0;
}
static void ax_writer(void* arg) {
    (void)arg;
    for (int i = 0;; i ^= 1) {
        semaphoreWait(&ax_sfull);
        AxSlot* s = &ax_slot[i];
        if (!s->len) break;   // terminator
        if (!ax_wfail) {
            u64 t = armGetSystemTick();
            if (ax_wwrite(s->off, s->buf, s->len)) ax_wfail = 1;
            ax_wr_ticks += armGetSystemTick() - t;
            ax_wd_tick();
        }
        semaphoreSignal(&ax_sfree);
    }
}

// filePut fast path. Returns 0 ok, 1 write failed, 2 payload incomplete. 0.6.3: stops at the first write failure (the
// caller drops the client) and hashes the payload (SHA-256, CPU crypto extensions) while the writer thread writes.
static int ax_put_direct(FsFileSystem* fs, const char* fsp_tmp, u64 n, int can_write, u64* t_rx, u64* t_wait, u64* t_alloc, int* threaded, u8* hash) {
    const u64 HALF = CAP_SIZE / 2;
    int have_file = 0;
    *t_rx = *t_wait = *t_alloc = 0; *threaded = 0; ax_wfail = 0; ax_wr_ticks = 0;
    if (can_write && fs) {
        u64 t = armGetSystemTick();
        fsFsDeleteFile(fs, fsp_tmp);
        // Size is reserved in 4 MB SetSize steps by the writer (ax_reserve), overlapped with recv. Measured on Erista, 200 MB:
        // full preallocation up front = 1.5 s serial; Append growth per write = 2x slower SD writes (22 s vs 12 s).
        ax_wsize = 0; ax_wtotal = n;
        if (R_SUCCEEDED(fsFsCreateFile(fs, fsp_tmp, 0, 0)) && R_SUCCEEDED(fsFsOpenFile(fs, fsp_tmp, FsOpenMode_Write, &ax_wf))) have_file = 1;
        *t_alloc = armGetSystemTick() - t;
    }
    if (!have_file) ax_wfail = 1;
    Thread th; int use_thread = 0;
    if (have_file && n > HALF) {
        semaphoreInit(&ax_sfree, 2); semaphoreInit(&ax_sfull, 0);
        s32 prio = 0x2C; svcGetThreadPriority(&prio, CUR_THREAD_HANDLE);
        if (R_SUCCEEDED(threadCreate(&th, ax_writer, NULL, ax_wstack, sizeof ax_wstack, prio, -2))) {
            if (R_SUCCEEDED(threadStart(&th))) use_thread = 1; else threadClose(&th);
        }
    }
    *threaded = use_thread;
    u64 off = 0; int rx_ok = 1, i = 0;
    Sha256Context hctx; sha256ContextCreate(&hctx);
    u64 win_t = armGetSystemTick(), win_b = 0;
    while (off < n) {
        if (ax_wfail) break;   // SD full / write error: stop receiving (the client is dropped)
        u32 k = (u32)(n - off > HALF ? HALF : n - off);
        u8* buf = (u8*)g_cap_buf + (use_thread ? (u64)i * HALF : 0);
        if (use_thread) { u64 t = armGetSystemTick(); semaphoreWait(&ax_sfree); *t_wait += armGetSystemTick() - t; }
        u64 t = armGetSystemTick();
        int ok = ax_recv_rate(g_client_fd, buf, k, &win_t, &win_b);
        *t_rx += armGetSystemTick() - t;
        if (!ok) { rx_ok = 0; if (use_thread) semaphoreSignal(&ax_sfree); break; }
        sha256ContextUpdate(&hctx, buf, k);
        if (use_thread) { ax_slot[i] = (AxSlot){ off, k, buf }; semaphoreSignal(&ax_sfull); i ^= 1; }
        else if (!ax_wfail) {
            u64 tw = armGetSystemTick();
            if (ax_wwrite(off, buf, k)) ax_wfail = 1;
            ax_wr_ticks += armGetSystemTick() - tw;
        }
        off += k;
    }
    if (use_thread) {
        semaphoreWait(&ax_sfree); semaphoreWait(&ax_sfree);   // both slots written
        ax_slot[i] = (AxSlot){ 0, 0, NULL }; semaphoreSignal(&ax_sfull);
        threadWaitForExit(&th); threadClose(&th);
    }
    if (have_file) { if (R_FAILED(fsFileFlush(&ax_wf))) ax_wfail = 1; fsFileClose(&ax_wf); }
    sha256ContextGetHash(&hctx, hash);
    if (!rx_ok) { if (have_file) fsFsDeleteFile(fs, fsp_tmp); return 2; }
    if (ax_wfail) { if (have_file) fsFsDeleteFile(fs, fsp_tmp); return 1; }
    return 0;
}

// ---- theme-independent screen classes on the 160x90 grid (0.3.3). Rules measured on HOS 22.5 with the Basic White
// and Basic Black themes (Erista, 2026-12-01). The PC classifier (tools/swkit.py classify) uses the same rules.
enum { AXS_BLACK = 0, AXS_START = 1, AXS_HOME = 2, AXS_OTHER = 3, AXS_DIALOG = 4, AXS_PICKER = 5, AXS_LOCK3 = 6 };
static const char* const ax_cls_name[] = { "black", "start", "home", "other", "dialog", "picker", "lock3" };
static int ax_lum(int x, int y) {
    int gx = x / 8, gy = y / 8; if (gx >= ax_gw) gx = ax_gw - 1; if (gy >= ax_gh) gy = ax_gh - 1;
    const u8* p = ax_grid + ((size_t)gy * ax_gw + gx) * 3;
    return (p[0] * 77 + p[1] * 150 + p[2] * 29) >> 8;
}
static int ax_spread(const short (*pts)[2], int n, int* mean) {
    int lo = 255, hi = 0, s = 0;
    for (int i = 0; i < n; i++) { int v = ax_lum(pts[i][0], pts[i][1]); s += v; if (v < lo) lo = v; if (v > hi) hi = v; }
    *mean = s / n; return hi - lo;
}
static int ax_classify(int* tile) {
    *tile = -1;
    if (ax_gw != AX_GW || ax_gh != AX_GH) return AXS_OTHER;
    int mx = 0; for (int i = 0; i < AX_GW * AX_GH * 3; i++) if (ax_grid[i] > mx) mx = ax_grid[i];
    if (mx < 20) return AXS_BLACK;   // display off / asleep
    // Dialog (Sleep / power prompt, both themes): uniform centre panel standing out from the dimmed top band. Checked
    // first: the dimmed HOME behind it still passes the HOME test.
    static const short D[5][2] = { {280, 240}, {1000, 240}, {640, 240}, {280, 410}, {1000, 410} };
    int dm; if (ax_spread(D, 5, &dm) <= 4 && abs(dm - ax_lum(640, 30)) >= 25) return AXS_DIALOG;
    // Profile picker ("Who is using the software?"): uniform lower panel, separator row at y=389, blurred top (both themes).
    static const short K[6][2] = { {100, 340}, {1200, 340}, {100, 620}, {1200, 620}, {400, 450}, {1000, 450} };
    static const short N[3][2] = { {300, 389}, {640, 389}, {1000, 389} };
    static const short KT[3][2] = { {640, 30}, {900, 250}, {1200, 120} };
    int km, nm, tm; if (ax_spread(K, 6, &km) <= 4 && ax_spread(N, 3, &nm) <= 4 && abs(nm - km) >= 12) { ax_spread(KT, 3, &tm); if (abs(tm - km) >= 20) return AXS_PICKER; }
    // Start ("Press A" after boot / wake): uniform news column on the left, uniform darker-or-lighter panel on the right,
    // house icon in the middle of the panel. HOME (no column) and dimmed dialogs (non-uniform) fail it.
    static const short L[5][2] = { {16, 40}, {16, 300}, {16, 600}, {368, 300}, {368, 40} };
    static const short R[5][2] = { {500, 150}, {1100, 200}, {500, 500}, {1100, 520}, {640, 250} };
    int lm, rm;
    if (ax_spread(L, 5, &lm) <= 6 && ax_spread(R, 5, &rm) <= 6 && rm - lm >= 15 && abs(ax_lum(820, 340) - rm) >= 80) return AXS_START;
    // HOME: uniform top band and the round icon row (9 circles at y=544, 90 px apart) standing out from the background.
    int bg = ax_lum(640, 30), top = 0, ic = 0, gp = 0;
    static const short T[3][2] = { {400, 30}, {640, 110}, {800, 30} };
    for (int i = 0; i < 3; i++) { int d = abs(ax_lum(T[i][0], T[i][1]) - bg); if (d > top) top = d; }
    for (int i = 0; i < 9; i++) if (abs(ax_lum(280 + 90 * i, 544) - bg) >= 10) ic++;
    for (int i = 0; i < 8; i++) if (abs(ax_lum(325 + 90 * i, 544) - bg) <= 6) gp++;
    if (top <= 8 && ic >= 6 && gp >= 5) {
        for (int i = 0; i < 6 && 235 + 270 * i < 1280; i++) {   // selected tile: cyan (light) / blue-grey (dark) outline above the tile
            const u8* p = ax_grid + ((size_t)(186 / 8) * ax_gw + (235 + 270 * i) / 8) * 3;
            if (p[1] - p[0] >= 30 && p[2] - p[0] >= 30 && p[1] >= 120) { *tile = i; break; }
        }
        return AXS_HOME;
    }
    // Screen Lock ("Press the same button three times", 0.4.6; measured on a Mariko with Basic White): uniform background,
    // house icon (dark block with a light window) inside a ring, three dot outlines at y=652. Relative to the background.
    static const short B3[8][2] = { {100, 100}, {1180, 100}, {100, 500}, {1180, 500}, {400, 346}, {880, 346}, {640, 200}, {640, 30} };
    static const short H3[4][2] = { {624, 328}, {656, 328}, {616, 370}, {664, 370} };
    static const short G3[4][2] = { {576, 288}, {696, 288}, {560, 368}, {712, 368} };
    static const short P3[3][2] = { {600, 652}, {640, 652}, {680, 652} };
    int b3, h3; if (ax_spread(B3, 8, &b3) <= 4 && ax_spread(H3, 4, &h3) <= 10 && abs(h3 - b3) >= 80 && abs(ax_lum(632, 348) - b3) <= 25 &&
                    abs(ax_lum(620, 652) - b3) <= 6 && abs(ax_lum(660, 652) - b3) <= 6) {
        int ok = 1;
        for (int i = 0; i < 4; i++) if (abs(ax_lum(G3[i][0], G3[i][1]) - b3) < 80) ok = 0;
        for (int i = 0; i < 3; i++) if (abs(ax_lum(P3[i][0], P3[i][1]) - b3) < 25) ok = 0;
        if (ok) return AXS_LOCK3;
    }
    return AXS_OTHER;
}

// ---- unlock_once as a state machine (0.3.3). Flag sdmc:/config/nx-autodev/unlock_once is written by rebootTo
// before a reboot; absent = nothing happens. One step at most every 2 s from the main loop, so commands keep working
// during the unlock (0.3.2 blocked for up to ~290 s). Presses: HOME on a black frame (wakes the display, at most every
// 8 s), ZR (0.4.0; A before) ONLY on a positively classified Start frame. Stops on HOME, an application, 3 non-Start frames after a press,
// the press cap or 200 s after qlaunch. 0.3.2 classified by JPEG size, which matched dialogs too (the Sleep dialog is 81 KB).
#define AX_DIR     "/config/nx-autodev"
#define UNLOCK_FLAG "/config/nx-autodev/unlock_once"
#define UNLOCK_LOG  "/config/nx-autodev/unlock_once.log"
static struct { int active, stage, pressed, maxp, other, last; u64 t0, tq, step, wake; } ax_un;
static u64 ax_ms(u64 t0) { return armTicksToNs(armGetSystemTick() - t0) / 1000000ull; }
static void ax_unlock_log(const char* fmt, ...) {
    FsFileSystem* fs = ax_fs(); if (!fs) return;
    char buf[160]; va_list ap; va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf - 1, fmt, ap); va_end(ap);
    if (n <= 0) return; if (n > (int)sizeof buf - 2) n = sizeof buf - 2; buf[n++] = '\n';
    fsFsCreateFile(fs, UNLOCK_LOG, 0, 0);
    FsFile f; if (R_FAILED(fsFsOpenFile(fs, UNLOCK_LOG, FsOpenMode_Write | FsOpenMode_Append, &f))) return;
    s64 sz = 0; fsFileGetSize(&f, &sz); fsFileWrite(&f, sz, buf, n, FsWriteOption_Flush); fsFileClose(&f);
}
static void ax_unlock_begin(void) {
    FsFileSystem* fs = ax_fs(); FsDirEntryType type;
    if (!fs) return;
    const char* flag = UNLOCK_FLAG;
    if (R_FAILED(fsFsGetEntryType(fs, flag, &type)) || type != FsDirEntryType_File) return;
    int maxp = 6; char txt[48]; memset(txt, 0, sizeof txt); FsFile f; u64 got = 0;
    if (R_SUCCEEDED(fsFsOpenFile(fs, flag, FsOpenMode_Read, &f))) { fsFileRead(&f, 0, txt, sizeof txt - 1, FsReadOption_None, &got); fsFileClose(&f); }
    const char* m = strstr(txt, "max="); if (m) { int v = atoi(m + 4); if (v >= 1 && v <= 20) maxp = v; }
    Result drc = fsFsDeleteFile(fs, flag);   // first: a crash must never repeat this on every boot
    memset(&ax_un, 0, sizeof ax_un);
    ax_un.active = 1; ax_un.maxp = maxp; ax_un.last = -1; ax_un.t0 = armGetSystemTick();
    ax_unlock_log("unlock_once: flag %s, delete rc=0x%x, max ZR presses %d (grid classifier)", flag, (unsigned)drc, maxp);
}
static void ax_unlock_end(const char* why) {
    ax_unlock_log("unlock_once: %s; done after %llu ms, %d ZR presses", why, (unsigned long long)ax_ms(ax_un.t0), ax_un.pressed);
    ax_un.active = 0;
}
static void ax_unlock_step(void) {
    if (!ax_un.active) return;
    u64 now = ax_ms(ax_un.t0);
    if (ax_un.step && now - ax_un.step < (ax_un.stage ? 1000 : 500)) return;   // 0.6.1: 1 s steps after qlaunch (was 2 s)
    ax_un.step = now ? now : 1;
    if (!ax_un.stage) {
        u64 qpid = 0;
        if (R_SUCCEEDED(pmdmntGetProcessId(&qpid, 0x0100000000001000ULL)) && qpid) { ax_un.stage = 1; ax_un.tq = now; ax_unlock_log("unlock_once: qlaunch after %llu ms", (unsigned long long)now); }
        else if (now > 90000) ax_unlock_end("qlaunch not seen after 90 s, no presses");
        return;
    }
    if (now - ax_un.tq > 200000) { ax_unlock_end("200 s cap"); return; }
    u64 apid = 0;
    if (R_SUCCEEDED(pmdmntGetApplicationProcessId(&apid)) && apid) { ax_unlock_end("an application is running"); return; }
    int tile, cls = ax_grab() ? AXS_BLACK : ax_classify(&tile);   // capture failure is treated like a dark display (wake only)
    if (cls != ax_un.last) { ax_unlock_log("unlock_once: t=%llu ms class %s (jpeg %llu B)", (unsigned long long)now, ax_cls_name[cls], (unsigned long long)ax_jpeg); ax_un.last = cls; }
    if (cls == AXS_HOME) { ax_unlock_end("HOME reached"); return; }
    if (cls == AXS_BLACK) {
        // 0.6.1: after a remote reboot HOS shows the lock screen for ~1 s and then turns the display off by itself (measured
        // on the OLED with no input at all); it takes 1-2 HOME presses to come back. HOME every 2.5 s while black (was 8 s).
        if (!ax_un.wake || now - ax_un.wake >= 2500) { click((HidNpadButton)HiddbgNpadButton_Home); ax_un.wake = now; ax_unlock_log("unlock_once: HOME click (wake) at %llu ms", (unsigned long long)now); }
        return;
    }
    if (cls == AXS_START) {
        ax_un.other = 0;
        if (ax_un.pressed >= ax_un.maxp) { ax_unlock_end("press cap reached on the Start screen"); return; }
        click(HidNpadButton_ZR); ax_un.pressed++;   // 0.4.0: ZR unlocks the Start screen like A, but is ignored by HOME and dialogs
        ax_unlock_log("unlock_once: press ZR %d/%d at %llu ms", ax_un.pressed, ax_un.maxp, (unsigned long long)now);
        return;
    }
    if (cls == AXS_LOCK3) {   // 0.4.6: Screen Lock on: the same button three times (ZR x3, 100 ms apart since 0.6.0)
        ax_un.other = 0;
        if (ax_un.pressed >= ax_un.maxp) { ax_unlock_end("press cap reached on the Screen Lock screen"); return; }
        for (int i = 0; i < 3; i++) { click(HidNpadButton_ZR); if (i < 2) svcSleepThread(100000000ull); }   // 0.6.0: 100 ms gaps (was 300)
        ax_un.pressed++;
        ax_unlock_log("unlock_once: Screen Lock: ZR x3 (%d/%d) at %llu ms", ax_un.pressed, ax_un.maxp, (unsigned long long)now);
        return;
    }
    if (ax_un.pressed && ++ax_un.other >= 3) ax_unlock_end("past the Start screen (not HOME)");
}

// ---- HOME LED (0.6.8): automatic status light on every attached controller with a HOME LED. File transfer (fileGet /
// filePut) -> fast blink, any client command in the last 3 s -> slow fade in / out, otherwise off. `led <state>` pins a
// state until `led auto`. A pattern is sent only when the state changes, so an idle console makes no hidsys calls;
// a controller attached while lit gets the pattern at the next change.
enum { AXL_OFF = 0, AXL_ON, AXL_SLOW, AXL_FAST, AXL_TRIPLE, AXL_GAME, AXL_ATTENTION, AXL_COUNT };
static const char* const ax_led_names[] = { "off", "on", "slow", "fast", "triple", "game", "attention" };
static int ax_led_manual = -1, ax_led_cur = AXL_OFF; static u64 ax_led_act;
static u64 ax_last_apid;   // 0.6.9: set by ax_launch_poll (defined below); nonzero while an application runs
static int ax_led_parse(const char* m) { if (!strcmp(m, "auto")) return -1; for (int i = 0; i < AXL_COUNT; i++) if (!strcmp(m, ax_led_names[i])) return i; return -2; }
static int ax_led_apply(int st, int force, int* npads) {
    if (!force && st == ax_led_cur) return 0;
    HidsysNotificationLedPattern p; memset(&p, 0, sizeof p);
    #define AX_LC(i, inten, steps, fin) do { p.miniCycles[i].ledIntensity = inten; p.miniCycles[i].transitionSteps = steps; p.miniCycles[i].finalStepDuration = fin; } while (0)
    if (st == AXL_ON) p.startIntensity = 0xF;                                                                                       // steady
    else if (st == AXL_FAST) { p.baseMiniCycleDuration = 1; p.totalMiniCycles = 2; AX_LC(0, 0xF, 0, 6); AX_LC(1, 0, 0, 6); }        // 75 ms on / off (transfer)
    else if (st == AXL_SLOW) { p.baseMiniCycleDuration = 8; p.totalMiniCycles = 2; AX_LC(0, 0xF, 0xF, 0); AX_LC(1, 0, 0xF, 0); }   // 1.5 s fade in / out (activity)
    else if (st == AXL_TRIPLE) { p.baseMiniCycleDuration = 2; p.totalMiniCycles = 9; for (int i = 0; i < 6; i++) AX_LC(i, (i & 1) ? 0 : 0xF, 0, 10); for (int i = 6; i < 9; i++) AX_LC(i, 0, 0, 0xF); }   // 3 x 250 ms blinks + ~1.1 s pause
    else if (st == AXL_GAME) { p.baseMiniCycleDuration = 8; p.totalMiniCycles = 3; AX_LC(0, 0xF, 0, 2); AX_LC(1, 0, 0, 0xF); AX_LC(2, 0, 0, 5); }   // 200 ms on, 2 s off (application running, no PC traffic)
    else if (st == AXL_ATTENTION) { p.baseMiniCycleDuration = 8; p.totalMiniCycles = 3; AX_LC(0, 0xF, 0, 0xF); AX_LC(1, 0xF, 0, 3); AX_LC(2, 0, 0, 2); }   // on 1.8 s, off 0.2 s: operator must act on the console
    #undef AX_LC
    s32 n = 0, ok = 0;
    if (hosversionAtLeast(7, 0, 0) && R_SUCCEEDED(hidsysInitialize())) {
        HidsysUniquePadId ids[8];
        if (R_SUCCEEDED(hidsysGetUniquePadIds(ids, 8, &n))) for (s32 i = 0; i < n; i++) if (R_SUCCEEDED(hidsysSetNotificationLedPattern(&p, ids[i]))) ok++;
        hidsysExit();
    }
    ax_led_cur = st;
    if (npads) *npads = (int)n;
    return (int)ok;
}
static void ax_led_tick(void) {   // main loop, after every wake (poll wakes at least every 1-5 s, so "off" follows within ~5 s)
    int want = ax_led_manual >= 0 ? ax_led_manual : (ax_led_act && armTicksToNs(armGetSystemTick() - ax_led_act) < 3000000000ull) ? AXL_SLOW : ax_last_apid ? AXL_GAME : AXL_OFF;
    ax_led_apply(want, 0, NULL);
}

// ---- clients (0.3.3): activity table for the client cap / idle reaping, auth state, input ownership
#define AX_MAXCLI 8   // 0.8.5: initial tcp buffers 16+16 KiB (was 32+64) in the same 512 KiB bsd pool: ~15 sockets; cap 8 keeps room for accept(), the audio sender and buffer growth. 0.3.3-0.8.4: cap 3 (4 sockets measured)
#define AX_IDLE_MS (10ull * 60 * 1000)
typedef struct { int fd; u8 authed; u64 last; } AxCli;
static AxCli ax_cli[AX_MAXCLI + 1];
static int g_input_fd = -1, g_click_fd = -1;   // client that holds buttons / sticks; client waiting for clickSeq's "done"
static char ax_token[65]; static int ax_token_len, ax_mem_allowed, ax_fg_allowed;   // 0.6.8: ax_fg_allowed = raw fuel-gauge i2c in perfStat
static AxCli* ax_cli_get(int fd) { for (int i = 0; i <= AX_MAXCLI; i++) if (ax_cli[i].fd == fd && fd > 0) return &ax_cli[i]; return NULL; }
static void ax_cli_add(int fd) { for (int i = 0; i <= AX_MAXCLI; i++) if (ax_cli[i].fd <= 0) { ax_cli[i] = (AxCli){ fd, 0, armGetSystemTick() }; return; } }
static void ax_cli_touch(int fd) { AxCli* c = ax_cli_get(fd); if (c) c->last = armGetSystemTick(); }
static int ax_cli_count(void) { int n = 0; for (int i = 0; i <= AX_MAXCLI; i++) if (ax_cli[i].fd > 0) n++; return n; }
static int ax_cli_oldest_f(int except, int unauthed_only, u64 min_idle_ms) {
    int fd = -1; u64 t = ~0ull;
    for (int i = 0; i <= AX_MAXCLI; i++) {
        AxCli* c = &ax_cli[i];
        if (c->fd <= 0 || c->fd == except || (unauthed_only && c->authed)) continue;
        if (min_idle_ms && armTicksToNs(armGetSystemTick() - c->last) / 1000000ull < min_idle_ms) continue;
        if (c->last < t) { t = c->last; fd = c->fd; }
    }
    return fd;
}
// 0.6.3: who makes room when a client connects over the cap. Without a token: the least recently active client. With a
// token: an unauthenticated one first, then an authenticated one idle for 30 s, else the new client itself.
// 0.8.5: a client active in the last 30 s is never dropped (the old policy reset a busy runner mid-command: WinError
// 10054 on 12-14). If nobody may go, the new client gets "ERR busy" and is closed (see main.c).
static int ax_cli_victim(int newfd) {
    int fd;
    if (ax_token_len) { fd = ax_cli_oldest_f(newfd, 1, 0); if (fd > 0) return fd; }
    fd = ax_cli_oldest_f(newfd, 0, 30000); if (fd > 0) return fd;
    return newfd;
}
static void ax_release_inputs(void) {   // a client that held buttons went away: never leave a button held
    if (!bControllerIsInitialised) return;
    controllerState.buttons = 0;
    controllerState.analog_stick_l.x = controllerState.analog_stick_l.y = 0;
    controllerState.analog_stick_r.x = controllerState.analog_stick_r.y = 0;
    hiddbgSetHdlsState(controllerHandle, &controllerState);
}
static void ax_cli_gone(int fd) {
    AxCli* c = ax_cli_get(fd); if (c) c->fd = 0;
    if (fd == g_input_fd) { g_input_fd = -1; ax_release_inputs(); }
    if (fd == g_click_fd) g_click_fd = -1;
}
// Optional shared secret: sdmc:/config/nx-autodev/token (first line, <= 64 chars). Present = every client must send
// "auth <token>" first. Memory peek/poke/pointer/freeze commands need sdmc:/config/nx-autodev/allow_memory
// (also creates the freeze thread; without it that 32 KB stack stays on the heap).
static void ax_security_init(void) {
    FsFileSystem* fs = ax_fs(); if (!fs) return;
    FsFile f; u64 got = 0; char buf[80]; memset(buf, 0, sizeof buf);
    if (R_SUCCEEDED(fsFsOpenFile(fs, AX_DIR "/token", FsOpenMode_Read, &f))) {
        fsFileRead(&f, 0, buf, sizeof buf - 1, FsReadOption_None, &got); fsFileClose(&f);
        int n = 0; while (n < 64 && buf[n] > ' ' && buf[n] < 127) n++;
        if (n >= 8) { memcpy(ax_token, buf, n); ax_token[n] = 0; ax_token_len = n; }   // shorter tokens are ignored
    }
    FsDirEntryType t;
    ax_mem_allowed = R_SUCCEEDED(fsFsGetEntryType(fs, AX_DIR "/allow_memory", &t)) && t == FsDirEntryType_File;
    ax_fg_allowed = R_SUCCEEDED(fsFsGetEntryType(fs, AX_DIR "/allow_fuelgauge", &t)) && t == FsDirEntryType_File;
    // 0.6.3: a protected filePut was cut between "file -> file.bak" and "tmp -> file": put the old file back
    if (R_SUCCEEDED(fsFsOpenFile(fs, AX_DIR "/put_journal", FsOpenMode_Read, &f))) {
        char jp[FS_MAX_PATH], bak[FS_MAX_PATH]; memset(jp, 0, sizeof jp); got = 0;
        fsFileRead(&f, 0, jp, sizeof jp - 8, FsReadOption_None, &got); fsFileClose(&f);
        if (got > 1 && jp[0] == '/') {
            snprintf(bak, sizeof bak, "%s.bak", jp);
            if (R_FAILED(fsFsGetEntryType(fs, jp, &t)) && R_SUCCEEDED(fsFsGetEntryType(fs, bak, &t))) fsFsRenameFile(fs, bak, jp);
        }
        fsFsDeleteFile(fs, AX_DIR "/put_journal");
    }
}
static int ax_is_mem_cmd(const char* c) {
    return !strncmp(c, "peek", 4) || !strncmp(c, "poke", 4) || !strncmp(c, "pointer", 7) || !strncmp(c, "freeze", 6) || !strcmp(c, "unFreeze");
}
// returns 1 when the command was answered here (refused or auth handled)
static int ax_gate(int argc, char** argv) {
    AxCli* c = ax_cli_get(g_client_fd);
    if (!strcmp(argv[0], "auth")) {
        if (!ax_token_len) { printf("OK no token\n"); if (c) c->authed = 1; return 1; }
        int ok = argc == 2 && strlen(argv[1]) == (size_t)ax_token_len; u8 d = 0;
        for (int i = 0; i < ax_token_len; i++) d |= (u8)((ok ? argv[1][i] : 0) ^ ax_token[i]);   // constant time
        if (ok && !d) { if (c) c->authed = 1; printf("OK\n"); }
        else { printf("ERR auth (connection closed)\n"); g_drop_client = 1; }
        return 1;
    }
    if (ax_token_len && !(c && c->authed) && strcmp(argv[0], "getVersion")) { printf("ERR auth required\n"); return 1; }
    ax_led_act = armGetSystemTick();   // 0.6.8: HOME LED activity
    if (!ax_mem_allowed && ax_is_mem_cmd(argv[0])) { printf("ERR memory commands disabled (create config/nx-autodev/allow_memory)\n"); return 1; }
    if (!strcmp(argv[0], "press") || !strcmp(argv[0], "setStick")) g_input_fd = g_client_fd;
    if (!strcmp(argv[0], "clickSeq")) g_click_fd = g_client_fd;
    return 0;
}

// ---- 0.5.0 dev aids. Everything below runs on the sysmodule's own core 3 (npdm: lowest/highest cpu 3); applications get
// cores 0-2, so a sample never takes CPU time from the app. No screen capture is involved (capture costs GPU / memory
// bandwidth); the PC's telemetry sampling uses perfStat only.
static u32 ax_launches;   // application launches seen since the sysmodule started (= since boot)
static u64 ax_launch_t;
static void ax_launch_poll(void) {   // one pm:dmnt query per second from the main loop
    u64 now = armGetSystemTick();
    // 0.6.6: every 1 s without an application, every 5 s while one runs (a new launch shows up as a new pid, so only two
    // launches inside one 5 s window would be counted once); 10 % slack so a 5 s poll timeout never skips a round
    if (ax_launch_t && armTicksToNs(now - ax_launch_t) < (ax_last_apid ? 4500000000ull : 900000000ull)) return;
    ax_launch_t = now;
    u64 pid = 0;
    if (R_FAILED(pmdmntGetApplicationProcessId(&pid))) pid = 0;
    if (pid && pid != ax_last_apid) ax_launches++;
    ax_last_apid = pid;
}
static int ax_i2c_read16(I2cDevice dev, u8 reg, u16* out) {
    I2cSession s; if (R_FAILED(i2cOpenSession(&s, dev))) return 0;
    u8 v[2] = { 0, 0 };
    int ok = R_SUCCEEDED(i2csessionSendAuto(&s, &reg, 1, I2cTransactionOption_All)) && R_SUCCEEDED(i2csessionReceiveAuto(&s, v, 2, I2cTransactionOption_All));
    i2csessionClose(&s);
    if (ok) *out = (u16)(v[0] | (v[1] << 8));
    return ok;
}
static s32 ax_temp_mc(TsDeviceCode dev, TsLocation loc) {
    s32 r = -1000000;
    if (hosversionAtLeast(14, 0, 0)) { TsSession s; if (R_SUCCEEDED(tsOpenSession(&s, dev))) { float t = 0; if (R_SUCCEEDED(tsSessionGetTemperature(&s, &t))) r = (s32)(t * 1000.0f); tsSessionClose(&s); } }
    else { s32 t = 0; if (R_SUCCEEDED(tsGetTemperature(loc, &t))) r = t * 1000; }
    return r;
}
static u32 ax_clock(PcvModuleId m) {
    ClkrstSession s; u32 hz = 0;
    if (R_SUCCEEDED(clkrstOpenSession(&s, m, 3))) { clkrstGetClockRate(&s, &hz); clkrstCloseSession(&s); }
    return hz;
}
// ---- 0.8.0 audio capture from grc:d (the continuous game-recording feed; PCM s16 stereo 48 kHz, 0x1000 per Transfer as in
// official sw, libnx grc.h). Nothing runs until audioStream is called; the reader thread exits when the command ends.
// Constraints (libnx grc.h, switchbrew GRC_services, SysDVR sysmodule/source/capture.c):
//  - grcdTransfer hangs unless the running application allows video capture (NACP video_capture, 0x3035, != 0): checked first.
//  - grcdBegin must run once per boot, from any session: a second Begin asserts grc; without it Transfer blocks. 0.8.1:
//    Begin is called before the first Transfer unless sdmc:/config/nx-autodev/grcd_begun records a Begin in this boot (boot = network clock - uptime, +-120 s), so a kit reload never calls it twice: it refuses instead.
#define AX_AU_RING 0x60000   // 0.8.8: 384 KB = 2.0 s (0.8.7 OLED: ring_hi hit 256 KB with perf polling in parallel, 8 drops); 256 KB = 1.36 s of audio between the reader and the sender (0.8.6: was 128 KB = 0.68 s; OLED 0.8.5 sil1 dropped 39 % of packets). pool_partition 2: keep the BSS growth small
#define AX_AU_CHUNK 0x20000  // largest chunk per length header (swkit rejects > 0x20000)
#define AX_AU_SNDBUF 0x20000 // 0.8.6: send buffer of the audio socket only (0.8.5 cut every socket's initial tx buffer to 16 KB)
#define AX_AU_PKT 0x1000
#define AX_AU_BEGUN "sdmc:/config/nx-autodev/grcd_begun"
static u8 ax_au_ring[AX_AU_RING] __attribute__((aligned(0x1000)));
static u8 ax_au_stack[0x4000] __attribute__((aligned(0x1000)));
static u64 ax_au_wr, ax_au_rd;            // ring byte counters (monotonic; written by one side each, __atomic)
static volatile int ax_au_run, ax_au_busy; // busy: reader thread alive (it may sit in a grc:d call)
static volatile u32 ax_au_drops, ax_au_pkts, ax_au_hiwat; static volatile u64 ax_au_frames, ax_au_ts0, ax_au_ts1;
static volatile Result ax_au_rc;
static int ax_au_open, ax_au_th_open;
static Thread ax_au_th;
// 0.8.9 diagnostics (root 2026-12-16: measure the drop cause before tuning). Per-second timeline (reader: drops, ring
// peak; sender: longest send, Wi-Fi bars from nifm, -1 = unavailable) and the gap list (kept-stream byte offset of
// each run of dropped packets, dropped bytes). Sent after AUDIO END as "AUDIO TL" / "AUDIO GAPS" lines.
#define AX_AU_TLN 700
#define AX_AU_GAPN 512
typedef struct { u16 drops, ring_kb, send_ms; s8 bars; u8 pad; } ax_au_tl_t;
static ax_au_tl_t ax_au_tl[AX_AU_TLN];
static u64 ax_au_t0, ax_au_gap_off[AX_AU_GAPN]; static u32 ax_au_gap_len[AX_AU_GAPN], ax_au_gapn; static int ax_au_lastdrop;
static volatile u64 ax_au_full_ms;   // first time the ring was full (ms after start, 0 = never)
static inline u32 ax_au_sec(void) { u64 s = armTicksToNs(armGetSystemTick() - ax_au_t0) / 1000000000ull; return s < AX_AU_TLN ? (u32)s : AX_AU_TLN - 1; }
// 0.8.10: cancellable audio Transfer. The reader uses its own grc:d session and sends Transfer (cmd 2) as an async
// request (svcSendAsyncRequestWithUserBuffer), waiting on the reply event in 100 ms slices. When the caller stops the
// reader while Transfer is still pending, the reader abandons it: it closes the event and the session, and the next
// stream opens a fresh session. A pending request may still own its packet and message buffers (the server can
// reply into them later), so each abandon retires that buffer pair until reboot; after AX_GS_GEN abandons new audio is
// refused. Before 0.8.10 a blocked Transfer kept the reader thread inside grc:d until the title exited (stuck=1).
#define AX_GS_GEN 4
static Service ax_gs; static int ax_gs_open;
static u8 ax_gs_msg[AX_GS_GEN][0x1000] __attribute__((aligned(0x1000)));
static u8 ax_gs_pkt[AX_GS_GEN][AX_AU_PKT] __attribute__((aligned(0x1000)));
static volatile u32 ax_gs_gen;   // = abandons this boot; buffer pair in use
static Result ax_gs_transfer(u8** pkt, u32* nf, u32* ds, u64* ts, int* abandoned) {
    *abandoned = 0;
    if (ax_gs_gen >= AX_GS_GEN) return MAKERESULT(Module_Libnx, LibnxError_OutOfMemory);
    if (!ax_gs_open) { Result r = smGetService(&ax_gs, "grc:d"); if (R_FAILED(r)) return r; ax_gs_open = 1; }
    u8* buf = ax_gs_pkt[ax_gs_gen]; u8* msg = ax_gs_msg[ax_gs_gen]; *pkt = buf;
    u32 st = GrcStream_Audio;
    SfBufferAttrs at = { .attr0 = SfBufferAttr_HipcMapAlias | SfBufferAttr_Out };
    SfBuffer b[8] = { { buf, AX_AU_PKT } };
    void* in = serviceMakeRequest(&ax_gs, 2, 0, sizeof st, false, at, b, 0, NULL, 0, NULL);
    memcpy(in, &st, sizeof st);
    memcpy(msg, armGetTls(), 0x100);
    Handle ev = INVALID_HANDLE;
    Result rc = svcSendAsyncRequestWithUserBuffer(&ev, msg, 0x1000, ax_gs.session);
    if (R_FAILED(rc)) return rc;
    for (;;) {
        s32 idx; rc = svcWaitSynchronization(&idx, &ev, 1, 100000000ll);
        if (R_SUCCEEDED(rc)) break;
        if (!__atomic_load_n(&ax_au_run, __ATOMIC_ACQUIRE)) {
            // close the handle only: serviceClose() first sends a sync CMIF close request, which queues behind the
            // pending Transfer and blocks (OLED K1b 2026-12-16: stuck=1, abandon completed only after the title relaunched)
            svcCloseHandle(ev); svcCloseHandle(ax_gs.session); memset(&ax_gs, 0, sizeof ax_gs); ax_gs_open = 0; ax_gs_gen++; *abandoned = 1;
            return MAKERESULT(Module_Kernel, KernelError_Cancelled);
        }
    }
    svcCloseHandle(ev);
    memcpy(armGetTls(), msg, 0x100);
    struct { u32 nf, ds; u64 ts; } o = {0}; void* out = NULL;
    rc = serviceParseResponse(&ax_gs, sizeof o, &out, 0, NULL, (SfOutHandleAttrs){0}, NULL);
    if (R_SUCCEEDED(rc) && out) { memcpy(&o, out, sizeof o); *nf = o.nf; *ds = o.ds; *ts = o.ts; }
    return rc;
}
static volatile u32 ax_au_abandoned;   // abandons by the current stream / probe
static void ax_au_reader(void* a) {
    (void)a;
    while (__atomic_load_n(&ax_au_run, __ATOMIC_ACQUIRE)) {
        u32 nf = 0, ds = 0; u64 ts = 0; u8* ax_au_pkt; int ab = 0;
        Result rc = ax_gs_transfer(&ax_au_pkt, &nf, &ds, &ts, &ab);
        if (ab) { ax_au_abandoned++; break; }
        if (R_FAILED(rc)) { ax_au_rc = rc; break; }
        if (ds > AX_AU_PKT) ds = AX_AU_PKT;
        ds &= ~3u;
        if (!ax_au_pkts) ax_au_ts0 = ts;
        ax_au_ts1 = ts; ax_au_frames += nf;
        u64 w = ax_au_wr, r = __atomic_load_n(&ax_au_rd, __ATOMIC_ACQUIRE);
        if (w - r + ds > ax_au_hiwat) ax_au_hiwat = (u32)(w - r + ds > AX_AU_RING ? AX_AU_RING : w - r + ds);
        {   u32 s = ax_au_sec(); u64 fill = w - r + ds; u16 kb = (u16)((fill > AX_AU_RING ? AX_AU_RING : fill) >> 10);
            if (kb > ax_au_tl[s].ring_kb) ax_au_tl[s].ring_kb = kb; }
        if (w - r + ds > AX_AU_RING) {
            ax_au_drops++; ax_au_tl[ax_au_sec()].drops++;
            if (!ax_au_full_ms) ax_au_full_ms = armTicksToNs(armGetSystemTick() - ax_au_t0) / 1000000ull + 1;
            if (ax_au_lastdrop && ax_au_gapn) ax_au_gap_len[ax_au_gapn - 1] += ds;
            else if (ax_au_gapn < AX_AU_GAPN) { ax_au_gap_off[ax_au_gapn] = w; ax_au_gap_len[ax_au_gapn++] = ds; }
            ax_au_lastdrop = 1;
        } else {
            ax_au_lastdrop = 0;
            u32 o = (u32)(w % AX_AU_RING), k = ds > AX_AU_RING - o ? AX_AU_RING - o : ds;
            memcpy(ax_au_ring + o, ax_au_pkt, k); memcpy(ax_au_ring, ax_au_pkt + k, ds - k);
            __atomic_store_n(&ax_au_wr, w + ds, __ATOMIC_RELEASE);
        }
        __atomic_add_fetch(&ax_au_pkts, 1, __ATOMIC_RELEASE);
    }
    __atomic_store_n(&ax_au_busy, 0, __ATOMIC_RELEASE);
}
static s64 ax_au_boot_epoch(void) {   // network clock at boot (s), -1 when the time service has no clock
    u64 now = 0; s64 r = -1;
    if (R_SUCCEEDED(timeInitialize())) { if (R_SUCCEEDED(timeGetCurrentTime(TimeType_Default, &now)) && now) r = (s64)now - (s64)(armGetSystemTick() / armGetSystemTickFreq()); timeExit(); }
    return r;
}
static int ax_au_begun_this_boot(s64 epoch) {   // 1 = file records a Begin in this boot (or cannot tell: no clock)
    if (!ax_sd()) return 1;   // the card is no longer kept mounted; without it we cannot tell
    FILE* f = fopen(AX_AU_BEGUN, "r"); if (!f) return 0;
    long long e = 0; int n = fscanf(f, "epoch=%lld", &e); fclose(f);
    if (n != 1 || epoch < 0 || e < 0) return 1;
    return llabs((long long)epoch - e) <= 120;
}
static int ax_au_start(int core, int prio) {   // 0 ok
    ax_au_abandoned = 0;
    ax_au_wr = ax_au_rd = 0; ax_au_drops = ax_au_pkts = ax_au_hiwat = 0; ax_au_frames = ax_au_ts0 = ax_au_ts1 = 0; ax_au_rc = 0;
    memset(ax_au_tl, 0, sizeof ax_au_tl); ax_au_gapn = 0; ax_au_lastdrop = 0; ax_au_full_ms = 0; ax_au_t0 = armGetSystemTick();
    if (ax_au_th_open) { if (R_FAILED(waitSingleHandle(ax_au_th.handle, 1000000000ull))) return -1; threadWaitForExit(&ax_au_th); threadClose(&ax_au_th); ax_au_th_open = 0; }   // a reader left stuck earlier that has since returned
    ax_au_run = 1; ax_au_busy = 1;
    if (R_FAILED(threadCreate(&ax_au_th, ax_au_reader, NULL, ax_au_stack, sizeof ax_au_stack, prio, core))) { ax_au_busy = 0; return -1; }
    if (R_FAILED(threadStart(&ax_au_th))) { threadClose(&ax_au_th); ax_au_busy = 0; return -1; }
    ax_au_th_open = 1;
    return 0;
}
static int ax_au_stop(u64 wait_ns) {   // 1 = reader exited and was closed, 0 = still inside grc:d (left running, flagged stuck)
    ax_au_run = 0;
    if (R_SUCCEEDED(waitSingleHandle(ax_au_th.handle, wait_ns))) { threadWaitForExit(&ax_au_th); threadClose(&ax_au_th); ax_au_th_open = 0; ax_au_busy = 0; return 1; }
    return 0;
}
static int ax_au_wait_first(u64 ns) {   // 1 = data, 0 = reader failed (ax_au_rc), -1 = nothing within ns
    u64 t0 = armGetSystemTick();
    while (armTicksToNs(armGetSystemTick() - t0) < ns) {
        if (__atomic_load_n(&ax_au_pkts, __ATOMIC_ACQUIRE)) return 1;
        if (!__atomic_load_n(&ax_au_busy, __ATOMIC_ACQUIRE)) return 0;
        svcSleepThread(10000000ll);
    }
    return -1;
}
// sender thread: owns the detached client socket for the stream; closes it at the end
static u8 ax_au_txstack[0x4000] __attribute__((aligned(0x1000)));
static Thread ax_au_tx;
static volatile int ax_au_tx_busy; static int ax_au_tx_th_open; static int ax_au_tx_fd = -1; static u64 ax_au_tx_want;
static int g_detach_client;   // set by audioStream: the main loop forgets this client without closing it
static void ax_au_sender(void* a) {
    (void)a;
    const int fd = ax_au_tx_fd; const u64 want = ax_au_tx_want; u64 sent = 0; int ok = 1;
    u64 last = armGetSystemTick();
    u64 smax = 0, stot = 0; u32 sslow = 0; s32 bsec = -1;
    int nifm = R_SUCCEEDED(nifmInitialize(NifmServiceType_User));
    while (sent < want && ok) {
        u32 sec = ax_au_sec();
        if ((s32)sec != bsec) {   // Wi-Fi bars once per second (nifm exposes 0-3 bars only; no RSSI / link rate)
            bsec = (s32)sec; s8 b = -1;
            if (nifm) { NifmInternetConnectionType t; u32 st = 0; NifmInternetConnectionStatus cs;
                if (R_SUCCEEDED(nifmGetInternetConnectionStatus(&t, &st, &cs))) b = (s8)st; }
            ax_au_tl[sec].bars = b;
        }
        u64 r = ax_au_rd, wv = __atomic_load_n(&ax_au_wr, __ATOMIC_ACQUIRE);
        u64 avail = wv - r; if (avail > want - sent) avail = want - sent;
        if (!avail) {
            if (!__atomic_load_n(&ax_au_busy, __ATOMIC_ACQUIRE)) break;   // reader ended (title exited / grc error)
            if (armTicksToNs(armGetSystemTick() - last) > 5000000000ull) break;   // no audio for 5 s
            svcSleepThread(10000000ll); continue;
        }
        u32 o = (u32)(r % AX_AU_RING); u32 k = (u32)(avail > AX_AU_RING - o ? AX_AU_RING - o : avail);
        if (k > AX_AU_CHUNK) k = AX_AU_CHUNK;
        u8 hdr[4] = { (u8)k, (u8)(k >> 8), (u8)(k >> 16), (u8)(k >> 24) };
        u64 t1 = armGetSystemTick();
        if (!ax_send_all(fd, hdr, 4) || !ax_send_all(fd, ax_au_ring + o, k)) ok = 0;
        u64 dms = armTicksToNs(armGetSystemTick() - t1) / 1000000ull;
        stot += dms; if (dms > smax) smax = dms; if (dms > 100) sslow++;
        { u32 s = ax_au_sec(); u16 d = (u16)(dms > 65535 ? 65535 : dms); if (d > ax_au_tl[s].send_ms) ax_au_tl[s].send_ms = d; }
        __atomic_store_n(&ax_au_rd, r + k, __ATOMIC_RELEASE);
        sent += k; last = armGetSystemTick();
    }
    if (nifm) nifmExit();
    u32 nsec = ax_au_sec() + 1;
    int stopped = ax_au_stop(1000000000ull);
    if (ok) {
        static char ln[1024]; static const u8 z[4] = { 0, 0, 0, 0 };
        int n = snprintf(ln, sizeof ln, "AUDIO END bytes=%llu pkts=%u frames=%llu drops=%u ts0=%llu ts1=%llu rc=0x%x stuck=%d ring_hi=%u"
                         " send_max_ms=%llu send_slow=%u send_ms=%llu full_ms=%llu gaps=%u tl=%u abandoned=%u gen=%u\n", (unsigned long long)sent,
                         ax_au_pkts, (unsigned long long)ax_au_frames, ax_au_drops, (unsigned long long)ax_au_ts0, (unsigned long long)ax_au_ts1, ax_au_rc, !stopped, ax_au_hiwat,
                         (unsigned long long)smax, sslow, (unsigned long long)stot, (unsigned long long)(ax_au_full_ms ? ax_au_full_ms - 1 : 0), ax_au_gapn, nsec, ax_au_abandoned, ax_gs_gen);
        if (ax_send_all(fd, z, 4) && ax_send_all(fd, (const u8*)ln, (u64)n)) {
            // "AUDIO TL s,drops,ring_kb,send_ms,bars;..." and "AUDIO GAPS off:len,..." (kept-stream byte offsets), 1 KB lines
            int okl = 1;
            for (u32 i = 0; i < nsec && okl;) {
                int m = snprintf(ln, sizeof ln, "AUDIO TL ");
                for (; i < nsec && m < (int)sizeof ln - 40; i++)
                    m += snprintf(ln + m, sizeof ln - m, "%u,%u,%u,%u,%d;", i, ax_au_tl[i].drops, ax_au_tl[i].ring_kb, ax_au_tl[i].send_ms, ax_au_tl[i].bars);
                ln[m++] = '\n'; okl = ax_send_all(fd, (const u8*)ln, (u64)m);
            }
            for (u32 i = 0; i < ax_au_gapn && okl;) {
                int m = snprintf(ln, sizeof ln, "AUDIO GAPS ");
                for (; i < ax_au_gapn && m < (int)sizeof ln - 40; i++)
                    m += snprintf(ln + m, sizeof ln - m, "%llu:%u,", (unsigned long long)ax_au_gap_off[i], ax_au_gap_len[i]);
                ln[m++] = '\n'; okl = ax_send_all(fd, (const u8*)ln, (u64)m);
            }
            if (okl) ax_send_all(fd, (const u8*)"AUDIO DONE\n", 11);
        }
    }
    shutdown(fd, SHUT_RDWR); close(fd);
    __atomic_store_n(&ax_au_tx_busy, 0, __ATOMIC_RELEASE);
}
// 0.8.2: Begin once per process first (in memory), the boot marker file only across kit reloads. 0 ok, 1 = error printed.
_Static_assert(offsetof(NacpStruct, video_capture) == 0x3035 && offsetof(NacpStruct, screenshot) == 0x3034, "NACP layout");   // 0.8.3: 0.8.0-0.8.2 read 0x3034 (screenshot)
static int ax_au_begun_proc;
static int ax_au_ensure_begin(int beg, const char** begun) {
    *begun = "boot";
    if (ax_au_begun_proc) { *begun = "proc"; return 0; }
    s64 ep = ax_au_boot_epoch();
    if (ax_au_begun_this_boot(ep)) return 0;
    if (beg == 2) { *begun = "none"; return 0; }   // 0.8.10 grcProbe test mode: never Begin, no check (forces a blocking Transfer on a fresh boot)
    if (beg == 1) { printf("ERR begin=skip but no grcdBegin is recorded for this boot (Transfer would block)\n"); return 1; }
    ax_sd();
    FILE* f = fopen(AX_AU_BEGUN, "w"); if (f) { fprintf(f, "epoch=%lld\n", (long long)ep); fclose(f); }   // record before calling: a crash in Begin must not allow a retry
    ax_au_begun_proc = 1;
    Result rb = grcdBegin();
    if (R_FAILED(rb)) { printf("ERR grcdBegin rc=0x%x\n", rb); return 1; }
    *begun = "new";
    return 0;
}
// 0.8.2 grcProbe video: a video-stream reader (SysDVR buffer size) that only counts packets; used to tell "no recording
// session for this title" (video and audio both block) from "recording runs, audio feed empty".
#define AX_VP_BUF 0x32000
static u8 ax_vp_buf[AX_VP_BUF] __attribute__((aligned(0x1000)));
static u8 ax_vp_stack[0x4000] __attribute__((aligned(0x1000)));
static volatile int ax_vp_run, ax_vp_busy; static volatile u32 ax_vp_pkts; static volatile u64 ax_vp_bytes; static volatile Result ax_vp_rc;
static int ax_vp_th_open; static Thread ax_vp_th;
static void ax_vp_reader(void* a) {
    (void)a;
    while (__atomic_load_n(&ax_vp_run, __ATOMIC_ACQUIRE)) {
        u32 nf = 0, ds = 0; u64 ts = 0;
        Result rc = grcdTransfer(GrcStream_Video, ax_vp_buf, AX_VP_BUF, &nf, &ds, &ts);
        if (R_FAILED(rc) && rc != 0xcd4) { ax_vp_rc = rc; break; }   // 0xcd4 (2212-0006): IDR frame larger than the buffer (SysDVR #91), keep going
        ax_vp_bytes += ds; __atomic_add_fetch(&ax_vp_pkts, 1, __ATOMIC_RELEASE);
    }
    __atomic_store_n(&ax_vp_busy, 0, __ATOMIC_RELEASE);
}
static int ax_hid_ready;   // hid opened lazily by the first inputState (shared memory mapping only, no style / config changes)

static int ax_cmd(int argc, char** argv)
{
    const char* c = argv[0];
    if (!strcmp(c, "perfStat")) {   // 0.5.0: clocks / temperatures / battery for telemetry sampling (no capture)
        u64 t0 = armGetSystemTick();
        u32 cpu = 0, gpu = 0, emc = 0;
        if (R_SUCCEEDED(clkrstInitialize())) { cpu = ax_clock(PcvModuleId_CpuBus); gpu = ax_clock(PcvModuleId_GPU); emc = ax_clock(PcvModuleId_EMC); clkrstExit(); }
        s32 soc = -1000000, pcb = -1000000;
        if (R_SUCCEEDED(tsInitialize())) { soc = ax_temp_mc(TsDeviceCode_LocationInternal, TsLocation_Internal); pcb = ax_temp_mc(TsDeviceCode_LocationExternal, TsLocation_External); tsExit(); }
        u32 batt = 0; PsmChargerType ct = PsmChargerType_Unconnected; int have_psm = 0;
        int ma = 0, ma_avg = 0, mv = 0, have_fg = 0; u16 v;
        if (R_SUCCEEDED(psmInitialize())) { psmGetBatteryChargePercentage(&batt); psmGetChargerType(&ct); PsmBatteryChargeInfoFields bf; if (hosversionAtLeast(10, 0, 0) && R_SUCCEEDED(psmGetBatteryChargeInfoFields(&bf))) mv = (int)bf.battery_charge_milli_voltage; psmExit(); have_psm = 1; }
        // 0.6.8: raw MAX17050 reads share the bus with ptm / psm (suspected ptm fatal 2011-0102): only with config/nx-autodev/allow_fuelgauge
        if (ax_fg_allowed && R_SUCCEEDED(i2cInitialize())) {   // MAX17050 fuel gauge: Current 0x0A / AvgCurrent 0x0B (1.5625 uV / 5 mOhm = 0.3125 mA), VCell 0x09
            if (ax_i2c_read16(I2cDevice_Max17050, 0x0A, &v)) { ma = (int)((s16)v) * 3125 / 10000; have_fg = 1; }
            if (ax_i2c_read16(I2cDevice_Max17050, 0x0B, &v)) ma_avg = (int)((s16)v) * 3125 / 10000;
            if (ax_i2c_read16(I2cDevice_Max17050, 0x09, &v)) mv = (int)((v >> 3) * 625 / 1000);
            i2cExit();
        }
        u32 perf = 99;
        if (R_SUCCEEDED(apmInitialize())) { ApmPerformanceMode pm; if (R_SUCCEEDED(apmGetPerformanceMode(&pm))) perf = (u32)pm; apmExit(); }
        u64 pid = 0, tid = 0;
        if (R_SUCCEEDED(pmdmntGetApplicationProcessId(&pid)) && pid) pminfoGetProgramId(&tid, pid);
        printf("PERF cpu_hz=%u gpu_hz=%u emc_hz=%u soc_mc=%d pcb_mc=%d battery=%u charger=%d batt_ma=%d batt_avg_ma=%d batt_mv=%d fuel_gauge=%d perf=%u launches=%u title=%016llx uptime=%llu us=%llu\n",
               cpu, gpu, emc, (int)soc, (int)pcb, have_psm ? batt : 0, have_psm ? (int)ct : -1, ma, ma_avg, mv, have_fg, perf, ax_launches,
               (unsigned long long)tid, (unsigned long long)(armGetSystemTick() / armGetSystemTickFreq()), (unsigned long long)ax_us(t0));
        return 1;
    }
    if (!strcmp(c, "focus")) {   // 0.7.0: what is in front of the user, from console state (pdm play log), not pixels.
        // -> "FOCUS state=app|home|applet|asleep|unknown app=<id> front=<id>"
        // Measured on an Erista (HOS 22.5, 2026-12-11): the running application gets an InFocus event when it is in
        // front and OutOfFocus within ~1 s when HOME, the close prompt or sleep covers it (qlaunch then gets InFocus);
        // sleep adds a PowerStateChange (2 = sleep, 3 = wake). The hold-POWER menu (overlay) changes nothing here and is
        // not in screen captures either. state=app: no system screen covers the title. unknown: pdm unavailable.
        u64 apid = 0, atid = 0;
        if (R_SUCCEEDED(pmdmntGetApplicationProcessId(&apid)) && apid) pminfoGetProgramId(&atid, apid);
        const char* st = "unknown"; u64 front = 0;
        if (R_SUCCEEDED(pdmqryInitialize())) {
            s32 tot = 0, s0 = 0, e0 = 0;
            if (R_SUCCEEDED(pdmqryGetAvailablePlayEventRange(&tot, &s0, &e0)) && tot > 0) {
                static PdmPlayEvent ev[16]; s32 got = 0;
                s32 from = e0 - 15 < s0 ? s0 : e0 - 15;
                if (R_SUCCEEDED(pdmqryQueryPlayEvent(from, ev, 16, &got))) {
                    st = "none";
                    for (s32 i = got - 1; i >= 0; i--) {   // newest first
                        PdmPlayEvent* e = &ev[i];
                        if (e->play_event_type == PdmPlayEventType_PowerStateChange && e->event_data.power_state_change.value == 2) {
                            st = atid ? "asleep" : "none"; break;   // 0.7.0: a sleep event with no title running is stale (logged before a reboot: the console answering means it is awake)
                        }
                        if (e->play_event_type == PdmPlayEventType_Applet && e->event_data.applet.event_type == PdmAppletEventType_InFocus) {
                            front = ((u64)e->event_data.applet.program_id[0] << 32) | e->event_data.applet.program_id[1];
                            st = (atid && front == atid) ? "app" : front == 0x0100000000001000ULL ? "home" : "applet";
                            break;
                        }
                    }
                }
            }
            pdmqryExit();
        }
        if (atid && strcmp(st, "asleep")) {   // a library applet the title itself launched (controller 0x1003, swkbd, error applet
            // with the title alive) may not move pdm focus: any library-applet process (0100000000001xxx) other than qlaunch
            // (1000) and overlayDisp (100c), which are always up, counts as in front. Unmeasured on hardware.
            static u64 pids[96]; s32 np = 0;
            if (R_SUCCEEDED(svcGetProcessList(&np, pids, 96))) {
                for (s32 i = 0; i < np; i++) {
                    u64 pg = 0;
                    if (R_FAILED(pminfoGetProgramId(&pg, pids[i]))) continue;
                    if ((pg & ~0xFFFULL) == 0x0100000000001000ULL && pg != 0x0100000000001000ULL && pg != 0x010000000000100CULL) {
                        st = "applet"; front = pg; break;
                    }
                }
            }
        }
        printf("FOCUS state=%s app=%016llx front=%016llx\n", st, (unsigned long long)atid, (unsigned long long)front);
        return 1;
    }
    if (!strcmp(c, "audioStream")) {   // 0.8.0, see ax_au_* above
        int secs = argc > 1 ? atoi(argv[1]) : 0, core = 2, prio = 0x3F, force = 0, beg = 0;   // beg: 0 auto, 1 skip (never call Begin)
        for (int i = 2; i < argc; i++) {
            if (!strncmp(argv[i], "core=", 5)) core = atoi(argv[i] + 5);
            else if (!strncmp(argv[i], "prio=", 5)) prio = atoi(argv[i] + 5);
            else if (!strcmp(argv[i], "force")) force = 1;
            else if (!strcmp(argv[i], "begin=skip")) beg = 1;
            else if (!strcmp(argv[i], "begin=auto")) beg = 0;
        }
        if (secs < 1 || secs > 600 || core < 0 || core > 3 || prio < 44 || prio > 63) { printf("ERR audioStream <seconds 1-600> [core=0-3] [prio=44-63] [force] [begin=auto|skip]\n"); return 1; }
        if (ax_au_tx_busy) { printf("ERR an audio stream is already running\n"); return 1; }
        if (ax_au_tx_th_open) { threadWaitForExit(&ax_au_tx); threadClose(&ax_au_tx); ax_au_tx_th_open = 0; }
        if (ax_au_busy) { printf("ERR audio reader still inside grc:d from an earlier call (stuck until the title exits)\n"); return 1; }
        if (ax_gs_gen >= AX_GS_GEN) { printf("ERR grc:d audio abandoned %u times this boot (buffers retired): reboot\n", ax_gs_gen); return 1; }
        u64 apid = 0, atid = 0;
        if (R_FAILED(pmdmntGetApplicationProcessId(&apid)) || !apid || R_FAILED(pminfoGetProgramId(&atid, apid)) || !atid) { printf("ERR no title running\n"); return 1; }
        int vc = -1;   // NACP VideoCapture of the running title: 0 = off (grc:d would hang), 1 manual, 2 auto
        if (g_cap_buf && R_SUCCEEDED(nsInitialize())) {
            u64 act = 0;
            if (R_SUCCEEDED(nsGetApplicationControlData(NsApplicationControlSource_Storage, atid, (NsApplicationControlData*)g_cap_buf, sizeof(NsApplicationControlData), &act)) && act >= 0x4000)
                vc = ((const NsApplicationControlData*)g_cap_buf)->nacp.video_capture;   // 0.8.3: NacpStruct field (0x3035); 0x3034 is screenshot
            nsExit();
        }
        if (vc == 0) { printf("ERR title %016llx has video capture off (NACP video_capture=0): grc:d gives no audio\n", (unsigned long long)atid); return 1; }
        if (vc < 0 && !force) { printf("ERR could not read the title's NACP (add force to try anyway: grc:d hangs if capture is off)\n"); return 1; }
        if (!ax_au_open) { if (R_FAILED(grcdInitialize())) { printf("ERR grc:d unavailable\n"); return 1; } ax_au_open = 1; }
        // 0.8.1: Begin BEFORE the first Transfer. Measured on the OLED (HOS 22.5, 2026-12-16): without Begin, Transfer does
        // not fail, it blocks (rc=0 after 3 s, live game audio at -20 dBFS), so the 0.8.0 "Begin when Transfer fails" never ran.
        const char* begun;
        if (ax_au_ensure_begin(beg, &begun)) return 1;
        if (ax_au_start(core, prio)) { printf("ERR reader thread (core=%d prio=%d)\n", core, prio); return 1; }
        int w = ax_au_wait_first(3000000000ull);
        if (w <= 0) {
            int ok = ax_au_stop(1000000000ull);   // 0.8.10: a pending Transfer is abandoned within ~100 ms
            printf("ERR no audio from grc:d within 3 s (rc=0x%x stuck=%d abandoned=%u gen=%u)\n", ax_au_rc, !ok, ax_au_abandoned, ax_gs_gen);
            return 1;
        }
        int sb = AX_AU_SNDBUF; socklen_t sbl = sizeof sb;
        setsockopt(g_client_fd, SOL_SOCKET, SO_SNDBUF, &sb, sizeof sb);
        sb = 0; getsockopt(g_client_fd, SOL_SOCKET, SO_SNDBUF, &sb, &sbl);
        printf("AUDIO rate=48000 ch=2 bits=16 seconds=%d core=%d begun=%s sndbuf=%d ring=%d\n", secs, core, begun, sb, AX_AU_RING);
        fflush(stdout);
        // the stream runs on its own thread with this socket: the main loop keeps serving other clients (clip --audio
        // captures the screen on a second connection at the same time)
        ax_au_tx_fd = g_client_fd; ax_au_tx_want = (u64)secs * 48000ull * 4ull; ax_au_tx_busy = 1;
        // 0.8.7: the sender runs on core 3 (the sysmodule's core; the game uses 0-2) at 0x2C. 0.8.0-0.8.6 put it on the
        // reader's core at the reader's priority (default core 2, 0x3F = lowest): a busy game starved it, the ring filled
        // and the reader dropped packets (OLED 0.8.5 39 %, 0.8.6 14 %).
        if (R_FAILED(threadCreate(&ax_au_tx, ax_au_sender, NULL, ax_au_txstack, sizeof ax_au_txstack, 0x28, 3))   /* 0.8.8: 0x28, above the main loop (42) that serves perfStat */ || R_FAILED(threadStart(&ax_au_tx))) {
            ax_au_tx_busy = 0; ax_au_stop(1000000000ull); g_drop_client = 1; return 1;   // header already sent: the client sees a closed stream
        }
        ax_au_tx_th_open = 1; g_detach_client = 1;
        return 1;
    }
    if (!strcmp(c, "grcProbe")) {   // 0.8.2: grcProbe video|audio <seconds 1-30> [begin=auto|skip] -> "GRCPROBE stream=.. pkts=.. bytes=.. rc=.. stuck=.. begun=.. vc=.."
        int vid = argc > 1 && !strcmp(argv[1], "video"), aud = argc > 1 && !strcmp(argv[1], "audio");
        int secs = argc > 2 ? atoi(argv[2]) : 0, beg = 0;
        int pforce = 0;   // 0.8.10 test mode: skip the title / NACP checks (no title running: Transfer blocks, exercises the abandon path)
        for (int i = 3; i < argc; i++) { if (!strcmp(argv[i], "begin=skip")) beg = 1; else if (!strcmp(argv[i], "begin=none")) beg = 2; else if (!strcmp(argv[i], "force")) pforce = 1; }
        if (aud && ax_gs_gen >= AX_GS_GEN) { printf("ERR grc:d audio abandoned %u times this boot (buffers retired): reboot\n", ax_gs_gen); return 1; }
        if ((!vid && !aud) || secs < 1 || secs > 30) { printf("ERR grcProbe video|audio <seconds 1-30> [begin=auto|skip]\n"); return 1; }
        if (ax_au_tx_busy) { printf("ERR an audio stream is running\n"); return 1; }
        if (aud && ax_au_busy) { printf("ERR audio reader still inside grc:d from an earlier call (stuck until the title exits)\n"); return 1; }
        if (vid && ax_vp_busy) { printf("ERR video probe still inside grc:d from an earlier call (stuck until the title exits)\n"); return 1; }
        u64 apid = 0, atid = 0;
        if ((R_FAILED(pmdmntGetApplicationProcessId(&apid)) || !apid || R_FAILED(pminfoGetProgramId(&atid, apid)) || !atid) && !(pforce && aud)) { printf("ERR no title running\n"); return 1; }
        int vc = -1;
        if (atid && g_cap_buf && R_SUCCEEDED(nsInitialize())) {
            u64 act = 0;
            if (R_SUCCEEDED(nsGetApplicationControlData(NsApplicationControlSource_Storage, atid, (NsApplicationControlData*)g_cap_buf, sizeof(NsApplicationControlData), &act)) && act >= 0x4000)
                vc = ((const NsApplicationControlData*)g_cap_buf)->nacp.video_capture;   // 0.8.3: NacpStruct field (0x3035); 0x3034 is screenshot
            nsExit();
        }
        if (vc == 0 && !(pforce && aud)) { printf("ERR title %016llx has video capture off (NACP video_capture=0)\n", (unsigned long long)atid); return 1; }
        if (!ax_au_open) { if (R_FAILED(grcdInitialize())) { printf("ERR grc:d unavailable\n"); return 1; } ax_au_open = 1; }
        const char* begun;
        if (ax_au_ensure_begin(beg, &begun)) return 1;
        u32 pk = 0; u64 by = 0; Result rc = 0; int stopped;
        if (aud) {
            if (ax_au_start(2, 0x3F)) { printf("ERR reader thread\n"); return 1; }
            svcSleepThread((s64)secs * 1000000000ll);
            stopped = ax_au_stop(500000000ull);
            pk = ax_au_pkts; by = ax_au_wr + (u64)ax_au_drops * AX_AU_PKT; rc = ax_au_rc;
        } else {
            if (ax_vp_th_open) { threadWaitForExit(&ax_vp_th); threadClose(&ax_vp_th); ax_vp_th_open = 0; }
            ax_vp_pkts = 0; ax_vp_bytes = 0; ax_vp_rc = 0; ax_vp_run = 1; ax_vp_busy = 1;
            if (R_FAILED(threadCreate(&ax_vp_th, ax_vp_reader, NULL, ax_vp_stack, sizeof ax_vp_stack, 0x3F, 2)) || R_FAILED(threadStart(&ax_vp_th))) { ax_vp_busy = 0; printf("ERR reader thread\n"); return 1; }
            ax_vp_th_open = 1;
            svcSleepThread((s64)secs * 1000000000ll);
            ax_vp_run = 0;
            stopped = R_SUCCEEDED(waitSingleHandle(ax_vp_th.handle, 500000000ull));
            if (stopped) { threadWaitForExit(&ax_vp_th); threadClose(&ax_vp_th); ax_vp_th_open = 0; ax_vp_busy = 0; }
            pk = ax_vp_pkts; by = ax_vp_bytes; rc = ax_vp_rc;
        }
        printf("GRCPROBE stream=%s seconds=%d pkts=%u bytes=%llu rc=0x%x stuck=%d begun=%s vc=%d title=%016llx abandoned=%u gen=%u\n", vid ? "video" : "audio", secs, pk,
               (unsigned long long)by, rc, !stopped, begun, vc, (unsigned long long)atid, aud ? ax_au_abandoned : 0, ax_gs_gen);
        return 1;
    }    if (!strcmp(c, "led")) {   // 0.6.8: led auto|off|on|slow|fast|triple. auto (default) = the automatic status light (see ax_led_tick); any other state is pinned until led auto
        const char* m = argc > 1 ? argv[1] : "auto";
        int st = ax_led_parse(m);
        if (st == -2) { printf("ERR led auto|off|on|slow|fast|triple\n"); return 1; }
        ax_led_manual = st; int n = 0, ok = ax_led_apply(st < 0 ? AXL_SLOW : st, 1, &n);   // auto: this command is activity -> slow
        printf("OK led=%s pads=%d set=%d\n", m, n, ok);
        return 1;
    }
    if (!strcmp(c, "sysCheck")) {   // 0.5.0: console settings that matter for unattended use (swkit doctor)
        int hs = -1, cs = -1, lock = -1, theme = -1;
        if (R_SUCCEEDED(setsysInitialize())) {
            SetSysSleepSettings ss; if (R_SUCCEEDED(setsysGetSleepSettings(&ss))) { hs = ss.handheld_sleep_plan; cs = ss.console_sleep_plan; }
            bool b; if (R_SUCCEEDED(setsysGetLockScreenFlag(&b))) lock = b ? 1 : 0;
            ColorSetId id; if (R_SUCCEEDED(setsysGetColorSetId(&id))) theme = (int)id;
            setsysExit();
        }
        s64 fr = -1, tot = -1; FsFileSystem* fs = ax_fs();
        if (fs) { fsFsGetFreeSpace(fs, "/", &fr); fsFsGetTotalSpace(fs, "/", &tot); }
        printf("CHECK sleep_handheld=%d sleep_console=%d screen_lock=%d theme=%d sd_free=%lld sd_total=%lld launches=%u uptime=%llu\n",
               hs, cs, lock, theme, (long long)fr, (long long)tot, ax_launches, (unsigned long long)(armGetSystemTick() / armGetSystemTickFreq()));
        return 1;
    }
    if (!strcmp(c, "resStat")) {   // 0.6.1: kernel resource use of the System group (shared by am, qlaunch and every sysmodule)
        // and the applet pool: a leak per launch (sessions / events / threads) shows up here before am fails
        static const char* const nm[5] = { "mem", "threads", "events", "tmem", "sessions" };
        u64 h = 0; s64 cur[5], lim[5]; for (int r = 0; r < 5; r++) cur[r] = lim[r] = -1;
        if (R_SUCCEEDED(svcGetInfo(&h, InfoType_ResourceLimit, INVALID_HANDLE, 0)) && h) {
            for (int r = 0; r < 5; r++) { svcGetResourceLimitCurrentValue(&cur[r], (Handle)h, (LimitableResource)r); svcGetResourceLimitLimitValue(&lim[r], (Handle)h, (LimitableResource)r); }
            svcCloseHandle((Handle)h);
        }
        printf("RES");
        for (int r = 0; r < 5; r++) printf(" sys_%s=%lld/%lld", nm[r], (long long)cur[r], (long long)lim[r]);
        PmResourceLimitValues ap; memset(&ap, 0, sizeof ap);
        if (R_SUCCEEDED(pminfoGetAppletCurrentResourceLimitValues(&ap)))
            printf(" applet_mem=%llu applet_threads=%u applet_events=%u applet_tmem=%u applet_sessions=%u",
                   (unsigned long long)ap.physical_memory, ap.thread_count, ap.event_count, ap.transfer_memory_count, ap.session_count);
        printf(" launches=%u\n", ax_launches);
        return 1;
    }
    if (!strcmp(c, "setSleep")) {   // 0.6.0: setSleep <handheld 0-5|-1> <console 0-5|-1>: Auto-Sleep plans (5 = Never, -1 = keep)
        if (argc < 3) { printf("ERR usage: setSleep <handheld 0-5|-1> <console 0-5|-1>\n"); return 1; }
        int h = atoi(argv[1]), k = atoi(argv[2]);
        if (h < -1 || h > 7 || k < -1 || k > 7) { printf("ERR plans are 0-7 (5 = Never; 6-7 raw, seen on HOS 22) or -1 (keep)\n"); return 1; }
        if (R_FAILED(setsysInitialize())) { printf("ERR set:sys\n"); return 1; }
        SetSysSleepSettings ss; Result rc = setsysGetSleepSettings(&ss);
        int oh = ss.handheld_sleep_plan, ok_ = ss.console_sleep_plan;
        if (R_SUCCEEDED(rc)) {
            if (h >= 0) ss.handheld_sleep_plan = h;
            if (k >= 0) ss.console_sleep_plan = k;
            rc = setsysSetSleepSettings(&ss);
        }
        SetSysSleepSettings rb; int nh = -1, nk = -1;
        if (R_SUCCEEDED(setsysGetSleepSettings(&rb))) { nh = rb.handheld_sleep_plan; nk = rb.console_sleep_plan; }
        setsysExit();
        if (R_FAILED(rc)) { printf("ERR setsys rc=0x%x\n", (unsigned)rc); return 1; }
        printf("OK sleep_handheld=%d->%d sleep_console=%d->%d\n", oh, nh, ok_, nk);
        return 1;
    }
    if (!strcmp(c, "netTest")) {   // 0.5.0: netTest <pc-ip> <port> [word]: the console connects to the PC (firewall check) and sends one line
        if (argc < 3) { printf("ERR usage: netTest <ip> <port> [word]\n"); return 1; }
        struct sockaddr_in a; memset(&a, 0, sizeof a); a.sin_family = AF_INET; a.sin_port = htons((u16)atoi(argv[2]));
        if (inet_pton(AF_INET, argv[1], &a.sin_addr) != 1) { printf("ERR bad ip\n"); return 1; }
        int s = socket(AF_INET, SOCK_STREAM, 0); if (s < 0) { printf("ERR socket errno=%d\n", errno); return 1; }
        struct timeval tv = { 3, 0 }; setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
        u64 t0 = armGetSystemTick();
        // 0.6.3: non-blocking connect + 3 s poll (a blocking connect to a silent address held the loop ~75 s)
        int fl = fcntl(s, F_GETFL, 0); fcntl(s, F_SETFL, fl | O_NONBLOCK);
        int cr = connect(s, (struct sockaddr*)&a, sizeof a), e = cr ? errno : 0;
        if (cr && (e == EINPROGRESS || e == EAGAIN)) {
            struct pollfd pf = { .fd = s, .events = POLLOUT, .revents = 0 };
            int pr = poll(&pf, 1, 3000); socklen_t sl = sizeof e; e = 0;
            if (pr <= 0) e = ETIMEDOUT; else getsockopt(s, SOL_SOCKET, SO_ERROR, &e, &sl);
        }
        if (e) { close(s); printf("ERR connect errno=%d ms=%llu\n", e, (unsigned long long)(ax_us(t0) / 1000)); return 1; }
        fcntl(s, F_SETFL, fl);
        char line[96]; int n = snprintf(line, sizeof line, "nx-autodev netTest %s\n", argc > 3 ? argv[3] : "-");
        if (n < 0) n = 0; if (n >= (int)sizeof line) n = (int)sizeof line - 1;   // 0.6.3: snprintf returns the untruncated length
        int sent = send(s, line, n, 0); close(s);
        printf("OK connected ms=%llu sent=%d\n", (unsigned long long)(ax_us(t0) / 1000), sent);
        return 1;
    }
    if (!strcmp(c, "inputState")) {   // 0.5.0: physical controller state (handheld + players 1-8, OR-ed) for macro recording
        if (!ax_hid_ready) { if (R_FAILED(hidInitialize())) { printf("ERR hid\n"); return 1; } ax_hid_ready = 1; }
        // buttons = held now; seen = every button in hid's sample ring (17 deep) since the previous inputState, so a tap
        // shorter than the PC's poll interval is not lost.
        u64 btn = 0, seen = 0; s32 lx = 0, ly = 0, rx = 0, ry = 0;
        static HidNpadCommonState st[17];
        static u64 last[18];
        static const HidNpadIdType ids[] = { HidNpadIdType_Handheld, HidNpadIdType_No1, HidNpadIdType_No2, HidNpadIdType_No3, HidNpadIdType_No4,
                                             HidNpadIdType_No5, HidNpadIdType_No6, HidNpadIdType_No7, HidNpadIdType_No8 };
        for (unsigned i = 0; i < sizeof ids / sizeof ids[0]; i++) {
            for (int k = 0; k < 2; k++) {
                memset(st, 0, sizeof st);
                size_t n = ids[i] == HidNpadIdType_Handheld ? (k ? 0 : hidGetNpadStatesHandheld(ids[i], st, 17))
                                                           : (k ? hidGetNpadStatesJoyDual(ids[i], st, 17) : hidGetNpadStatesFullKey(ids[i], st, 17));
                if (!n || !(st[0].attributes & HidNpadAttribute_IsConnected)) continue;
                u64 *ls = &last[i * 2 + k];
                for (size_t j = 0; j < n; j++)   // newest first
                    if (st[j].sampling_number > *ls) seen |= st[j].buttons;
                *ls = st[0].sampling_number;
                btn |= st[0].buttons;
                if (!lx && !ly) { lx = st[0].analog_stick_l.x; ly = st[0].analog_stick_l.y; }
                if (!rx && !ry) { rx = st[0].analog_stick_r.x; ry = st[0].analog_stick_r.y; }
            }
        }
        printf("INPUT buttons=0x%llx seen=0x%llx lx=%d ly=%d rx=%d ry=%d\n", (unsigned long long)btn, (unsigned long long)(seen | btn),
               (int)lx, (int)ly, (int)rx, (int)ry);
        return 1;
    }
    if (!strcmp(c, "screenClass")) {   // -> "CLASS black|start|home|dialog|picker|lock3|other tile=<n|-1>" (theme-independent, see ax_classify)
        if (ax_grab()) { printf("ERR screenClass rc=%d\n", ax_rc); return 1; }
        int tile, cls = ax_classify(&tile);
        printf("CLASS %s tile=%d\n", ax_cls_name[cls], tile);
        return 1;
    }
    if (!strcmp(c, "launchTile")) {   // launchTile <0-5> [R|none]: verified HOME tile -> (R held) + A, waits for the application
        // HOS 18+ has no ns launch call for sysmodules (ns:dev LaunchApplication* ended at 17.0.1), so this is the HOME
        // menu route done on the console: no input at all unless a fresh frame shows HOME with exactly that tile selected.
        int want = argc > 1 ? atoi(argv[1]) : -1, holdR = !(argc > 2 && !strcmp(argv[2], "none"));
        if (argc < 2 || argc > 3 || argv[1][0] < '0' || argv[1][0] > '5' || argv[1][1] || (argc == 3 && strcmp(argv[2], "R") && strcmp(argv[2], "none"))) {
            printf("ERR launchTile <0-5> [R|none]\n"); return 1;
        }
        u64 pid = 0;
        if (R_SUCCEEDED(pmdmntGetApplicationProcessId(&pid)) && pid) { printf("ERR an application is running (close it first); no input sent\n"); return 1; }
        int tile = -1, cls = AXS_OTHER;
        for (int i = 0; i < 4; i++) {   // the tile highlight fades in after HOME appears
            if (!ax_grab()) cls = ax_classify(&tile);
            if (cls == AXS_HOME && tile == want) break;
            svcSleepThread(500000000ull);
        }
        if (cls != AXS_HOME || tile != want) { printf("ERR not on HOME with tile %d selected (class %s tile=%d); no input sent\n", want, ax_cls_name[cls], tile); return 1; }
        if (holdR) press(HidNpadButton_R);   // Atmosphere title override: R held while the program loads -> hbmenu, application mode
        click(HidNpadButton_A);
        u64 t0 = armGetSystemTick(), started = 0; pid = 0;
        int picks = 0; u64 deadline = 8000, picker_ms = 0;
        while (ax_ms(t0) < deadline) {
            if (R_SUCCEEDED(pmdmntGetApplicationProcessId(&pid)) && pid) { started = ax_ms(t0); break; }
            // 0.6.1: the profile picker comes before the process: checked every ~100 ms (was 500 ms), A at once (was +300 ms),
            // re-checked 150 ms later and A again only if the picker is still there. No A can reach hbmenu: it appears only
            // after the process exists, and the loop ends then.
            int tl;
            if (picks < 3 && !ax_grab() && ax_classify(&tl) == AXS_PICKER) {
                if (!picker_ms) picker_ms = ax_ms(t0);
                click(HidNpadButton_A); picks++; deadline = ax_ms(t0) + 8000;
                svcSleepThread(150000000ull);
                continue;
            }
            svcSleepThread(50000000ull);
        }
        if (holdR) {   // keep R until the process exists (+300 ms), at least 2 s like swkit's R+A
            u64 until = started ? started + 300 : 0; if (until < 1000) until = 1000;   // 0.6.1: floor 1 s (was 2 s); R matters when the process is created
            while (ax_ms(t0) < until) svcSleepThread(50000000ull);
            release(HidNpadButton_R);
        }
        if (!pid) { printf("ERR no application started (picker presses %d; check the screen)\n", picks); return 1; }
        u64 tid = 0; pminfoGetProgramId(&tid, pid);
        printf("OK pid=%llu title=%016llx ms=%llu override=%d picker=%d picker_ms=%llu\n", (unsigned long long)pid, (unsigned long long)tid, (unsigned long long)started, holdR, picks, (unsigned long long)picker_ms);
        return 1;
    }
    if (!strcmp(c, "appTiles")) {   // 0.6.8: application records in ns order (= HOME tile order, most recent first) -> "TILES n=<k> <tid> <tid> ..."
        static NsApplicationRecord rec[12]; s32 n = 0;
        if (R_FAILED(nsInitialize())) { printf("ERR ns unavailable\n"); return 1; }
        Result rc = nsListApplicationRecord(rec, 12, 0, &n);
        nsExit();
        if (R_FAILED(rc)) { printf("ERR nsListApplicationRecord rc=0x%x\n", (unsigned)rc); return 1; }
        printf("TILES n=%d", (int)n);
        for (s32 i = 0; i < n; i++) printf(" %016llx", (unsigned long long)rec[i].application_id);
        printf("\n");
        return 1;
    }
    if (!strcmp(c, "pixelPeekBin")) {
        if (!g_cap_buf) { printf("ERR no capture buffer\n"); return 1; }
        Result rc = 0; u64 n = ax_capture(&rc);
        if (!n) { printf("ERR pixelPeekBin rc=0x%x\n", (unsigned)rc); return 1; }
        printf("JPG %llu\n", (unsigned long long)n);
        fflush(stdout);
        if (!ax_send_all(g_client_fd, (const u8*)g_cap_buf, n)) g_drop_client = 1;   // up to 500 KB: never one big send()
        return 1;
    }
    if (!strcmp(c, "screenGrid")) {
        int w = argc > 2 ? atoi(argv[1]) : AX_GW, h = argc > 2 ? atoi(argv[2]) : AX_GH;
        if (ax_grab()) { printf("ERR screenGrid rc=%d\n", ax_rc); return 1; }
        if (w < 1 || w > ax_gw || h < 1 || h > ax_gh) { printf("ERR screenGrid W 1..%d H 1..%d\n", ax_gw, ax_gh); return 1; }
        printf("GRID %d %d\n", w, h);
        if (w == ax_gw && h == ax_gh) { fwrite(ax_grid, 1, (size_t)w * h * 3, stdout); return 1; }   // 0.5.1: native size in one write
        for (int y = 0; y < h; y++) {
            int y0 = y * ax_gh / h, y1 = (y + 1) * ax_gh / h; if (y1 <= y0) y1 = y0 + 1;
            for (int x = 0; x < w; x++) {
                int x0 = x * ax_gw / w, x1 = (x + 1) * ax_gw / w; if (x1 <= x0) x1 = x0 + 1;
                u32 s[3] = { 0, 0, 0 }, k = 0;
                for (int yy = y0; yy < y1; yy++) for (int xx = x0; xx < x1; xx++) { const u8* p = ax_grid + ((size_t)yy * ax_gw + xx) * 3; s[0] += p[0]; s[1] += p[1]; s[2] += p[2]; k++; }
                u8 px[3] = { (u8)(s[0] / k), (u8)(s[1] / k), (u8)(s[2] / k) };
                fwrite(px, 1, 3, stdout);
            }
        }
        return 1;
    }
    if (!strcmp(c, "pixelAt")) {
        int np = (argc - 1) / 2;
        if (np < 1 || np > 32 || (argc - 1) % 2) { printf("ERR pixelAt x y [x y ...] (1..32 points)\n"); return 1; }
        if (ax_grab()) { printf("ERR pixelAt rc=%d\n", ax_rc); return 1; }
        for (int i = 0; i < np; i++) {
            int x = atoi(argv[1 + 2 * i]), y = atoi(argv[2 + 2 * i]);
            if (x < 0 || y < 0 || x / 8 >= ax_gw || y / 8 >= ax_gh) { printf("%sERR", i ? " " : ""); continue; }
            const u8* p = ax_grid + ((size_t)(y / 8) * ax_gw + x / 8) * 3;
            printf("%s%02X%02X%02X", i ? " " : "", p[0], p[1], p[2]);
        }
        printf("\n");
        return 1;
    }
    if (!strcmp(c, "screenHash")) {
        if (ax_grab()) { printf("ERR screenHash rc=%d\n", ax_rc); return 1; }
        u8 g[8][9];
        for (int y = 0; y < 8; y++) for (int x = 0; x < 9; x++) {
            int y0 = y * ax_gh / 8, y1 = (y + 1) * ax_gh / 8, x0 = x * ax_gw / 9, x1 = (x + 1) * ax_gw / 9; u32 s = 0, k = 0;
            for (int yy = y0; yy < y1; yy++) for (int xx = x0; xx < x1; xx++) { const u8* p = ax_grid + ((size_t)yy * ax_gw + xx) * 3; s += (u32)(p[0] * 77 + p[1] * 150 + p[2] * 29) >> 8; k++; }
            g[y][x] = (u8)(k ? s / k : 0);
        }
        u64 hsh = 0;
        for (int y = 0; y < 8; y++) for (int x = 0; x < 8; x++) hsh = (hsh << 1) | (g[y][x] > g[y][x + 1] ? 1 : 0);
        printf("HASH %016llx\n", (unsigned long long)hsh);
        return 1;
    }
    if (!strcmp(c, "screenTiming")) {
        printf("TIMING capture_us=%llu decode_us=%llu jpeg=%llu rc=%d grid=%dx%d\n", (unsigned long long)ax_t_cap, (unsigned long long)ax_t_dec, (unsigned long long)ax_jpeg, ax_rc, ax_gw, ax_gh);
        return 1;
    }
    if (!strcmp(c, "sysinfo")) {
        char fw[0x20]; SetSysFirmwareVersion fv;
        u32 hv = hosversionGet();
        snprintf(fw, sizeof fw, "%u.%u.%u", (unsigned)HOSVER_MAJOR(hv), (unsigned)HOSVER_MINOR(hv), (unsigned)HOSVER_MICRO(hv));
        if (R_SUCCEEDED(setsysInitialize())) {   // __appInit closes set:sys after reading the version
            if (R_SUCCEEDED(setsysGetFirmwareVersion(&fv))) snprintf(fw, sizeof fw, "%s", fv.display_version);
            setsysExit();
        }
        u64 ams = 0, hw = 99;
        if (R_SUCCEEDED(splInitialize())) { splGetConfig((SplConfigItem)65000, &ams); splGetConfig(SplConfigItem_HardwareType, &hw); splExit(); }
        u32 batt = 0; PsmChargerType ct = PsmChargerType_Unconnected; int have_psm = 0;
        if (R_SUCCEEDED(psmInitialize())) { psmGetBatteryChargePercentage(&batt); psmGetChargerType(&ct); psmExit(); have_psm = 1; }
        u32 perf = 99;
        if (R_SUCCEEDED(apmInitialize())) { ApmPerformanceMode pm; if (R_SUCCEEDED(apmGetPerformanceMode(&pm))) perf = (u32)pm; apmExit(); }
        s32 temp_mc = -1;
        if (R_SUCCEEDED(tsInitialize())) {
            if (hosversionAtLeast(14, 0, 0)) { TsSession s; if (R_SUCCEEDED(tsOpenSession(&s, TsDeviceCode_LocationInternal))) { float t = 0; if (R_SUCCEEDED(tsSessionGetTemperature(&s, &t))) temp_mc = (s32)(t * 1000.0f); tsSessionClose(&s); } }
            else { s32 t = 0; if (R_SUCCEEDED(tsGetTemperature(TsLocation_Internal, &t))) temp_mc = t * 1000; }
            tsExit();
        }
        u64 tid = 0, pid = 0;
        if (R_SUCCEEDED(pmdmntGetApplicationProcessId(&pid)) && pid) pminfoGetProgramId(&tid, pid);
        struct mallinfo mi = mallinfo();
        printf("SYSINFO fw=%s ams=%u.%u.%u hw=%s uptime=%llu battery=%u charger=%d perf=%u temp_mc=%d heap_free=%u heap_used=%u title=%016llx launches=%u watchdog=%u wakes=%u\n",
               fw, (unsigned)((ams >> 56) & 0xff), (unsigned)((ams >> 48) & 0xff), (unsigned)((ams >> 40) & 0xff),
               hw <= 1 ? "erista" : hw <= 5 ? "mariko" : "?", (unsigned long long)(armGetSystemTick() / armGetSystemTickFreq()),
               have_psm ? batt : 0, have_psm ? (int)ct : -1, perf, (int)temp_mc, (unsigned)mi.fordblks, (unsigned)mi.uordblks, (unsigned long long)tid, ax_launches, (unsigned)ax_wd_fired, (unsigned)ax_wakes);
        return 1;
    }
    if (!strcmp(c, "fileList")) {   // 0.5.1: fs directory reads return the sizes in bulk (no stat per file)
        char p[FS_MAX_PATH], fsp[FS_MAX_PATH]; char* rel = argc > 1 ? argv[1] : (char*)"";
        FsFileSystem* fs = ax_fs();
        if (!fs || !g_cap_buf) { printf("ERR sd mount\n"); return 1; }
        if (rel[0]) { if (!ax_path(rel, p, sizeof p)) { printf("ERR bad path\n"); return 1; } } else snprintf(p, sizeof p, "sdmc:/");
        if (rel[0] && ax_read_protected(rel) && !ax_has_force(argc, argv, 2)) { printf("ERR protected path (add force)\n"); return 1; }
        ax_fspath(p, fsp);
        FsDir d;
        if (R_FAILED(fsFsOpenDirectory(fs, fsp, FsDirOpenMode_ReadDirs | FsDirOpenMode_ReadFiles, &d))) { printf("ERR cannot open %s\n", rel); return 1; }
        FsDirectoryEntry* ent = (FsDirectoryEntry*)g_cap_buf;
        const s64 cap = (s64)(CAP_SIZE / sizeof(FsDirectoryEntry));
        int n = 0; s64 got = 0;
        while (R_SUCCEEDED(fsDirRead(&d, &got, cap, ent)) && got > 0) {
            for (s64 k = 0; k < got; k++, n++) {
                if (ent[k].type == FsDirEntryType_Dir) printf("D - %s\n", ent[k].name);
                else printf("F %lld %s\n", (long long)ent[k].file_size, ent[k].name);
            }
        }
        fsDirClose(&d);
        printf("END %d\n", n);
        return 1;
    }
    if (!strcmp(c, "fileGet")) {
        if (ax_led_manual < 0) ax_led_apply(AXL_FAST, 0, NULL);   // 0.6.8: HOME LED fast blink during the transfer
        char p[FS_MAX_PATH];
        if (argc < 2 || !ax_path(argv[1], p, sizeof p)) { printf("ERR bad path\n"); return 1; }
        if (ax_read_protected(argv[1]) && !ax_has_force(argc, argv, 2)) { printf("ERR protected path (add force)\n"); return 1; }
        FsFileSystem* fs = ax_fs();
        if (!fs || !g_cap_buf) { printf("ERR sd mount\n"); return 1; }
        char fsp[FS_MAX_PATH]; ax_fspath(p, fsp);
        FsFile f; s64 n = 0;
        if (R_FAILED(fsFsOpenFile(fs, fsp, FsOpenMode_Read, &f))) { printf("ERR cannot open\n"); return 1; }
        if (R_FAILED(fsFileGetSize(&f, &n)) || n < 0) { fsFileClose(&f); printf("ERR size\n"); return 1; }
        // 0.6.0: off=<byte> max=<bytes> read a part (tail -f of a growing log); the reply adds the file's total size
        s64 total = n, start = 0, cap = -1;
        for (int k = 2; k < argc; k++) {
            if (!strncmp(argv[k], "off=", 4)) start = strtoll(argv[k] + 4, NULL, 10);
            else if (!strncmp(argv[k], "max=", 4)) cap = strtoll(argv[k] + 4, NULL, 10);
        }
        if (start < 0) start = 0;
        if (start > total) start = total;
        n = total - start;
        if (cap >= 0 && n > cap) n = cap;
        printf("FILE %lld size=%lld\n", (long long)n, (long long)total);
        fflush(stdout);
        // 0.3.3: data goes straight to the socket. A read error or a stalled client (SO_SNDTIMEO) aborts and closes the
        // connection, so the client sees a short transfer instead of zero-filled data reported as success.
        s64 off = 0;
        while (off < n) {
            u64 got = 0, want = (u64)(n - off) > CAP_SIZE ? CAP_SIZE : (u64)(n - off);
            if (R_FAILED(fsFileRead(&f, start + off, g_cap_buf, want, FsReadOption_None, &got)) || !got) { g_drop_client = 1; break; }
            if (!ax_send_all(g_client_fd, (const u8*)g_cap_buf, got)) { g_drop_client = 1; break; }
            off += (s64)got;
        }
        fsFileClose(&f);
        return 1;
    }
    if (!strcmp(c, "filePut")) {
        if (ax_led_manual < 0) ax_led_apply(AXL_FAST, 0, NULL);   // 0.6.8: HOME LED fast blink during the transfer
        static char ax_last_dir[FS_MAX_PATH];   // parent folder created by the previous filePut (cleared after a failed write)
        // 0.3.2: framing first. If the size does not parse, the payload length is unknown: reply and drop the client so
        // payload bytes are never parsed as commands (paths with spaces used to end up here).
        char* end = NULL; unsigned long long n = 0; int bad = argc < 3 || argc > 4;
        if (!bad) { n = strtoull(argv[2], &end, 10); bad = end == argv[2] || *end || argv[2][0] == '-' || n > (1ull << 40); }   // 0.5.1: was 4 GiB - 1 (exFAT cards hold larger files)
        if (!bad && argc == 4 && strcmp(argv[3], "force")) bad = 1;
        if (bad || !g_cap_buf || g_client_fd < 0) { printf("ERR filePut <path> <size> [force] (connection closed)\n"); g_drop_client = 1; return 1; }
        char p[FS_MAX_PATH], tmp[FS_MAX_PATH + 8];
        // 0.5.1: a bad / protected path is answered before the payload and the connection is closed (the client stops
        // sending), instead of receiving and discarding the whole file first.
        if (!ax_path(argv[1], p, sizeof p)) { printf("ERR bad path (connection closed)\n"); g_drop_client = 1; return 1; }
        int prot = ax_protected(argv[1]);
        if (prot && argc != 4) { printf("ERR protected path (add force) (connection closed)\n"); g_drop_client = 1; return 1; }
        u64 t0 = armGetSystemTick();
        FsFileSystem* fs = ax_fs();
        char fsp_tmp[FS_MAX_PATH], fsp[FS_MAX_PATH];
        if (fs) {   // create parent directories (skipped when the parent is the one created last time)
            char dir[FS_MAX_PATH]; snprintf(dir, sizeof dir, "%s", p);
            char* slash = strrchr(dir, '/'); if (slash) *slash = 0;
            if (strcmp(dir, ax_last_dir)) {
                for (char* s = dir + 6; *s; s++) if (*s == '/') { *s = 0; mkdir(dir, 0777); *s = '/'; }
                mkdir(dir, 0777);
                snprintf(ax_last_dir, sizeof ax_last_dir, "%s", dir);
            }
            snprintf(tmp, sizeof tmp, "%s.tmp", p);
            ax_fspath(tmp, fsp_tmp); ax_fspath(p, fsp);
        }
        u64 t_rx, t_wait, t_alloc; int thr; u8 hash[32];
        int r = ax_put_direct(fs, fsp_tmp, (u64)n, fs != NULL, &t_rx, &t_wait, &t_alloc, &thr, hash);
        if (r == 2) { printf("ERR payload incomplete (connection closed)\n"); g_drop_client = 1; return 1; }
        if (r == 1 || !fs) { ax_last_dir[0] = 0; printf("ERR write failed (connection closed)\n"); g_drop_client = 1; return 1; }   // 0.6.3: payload not drained
        // 0.6.3: protected files (exefs.nsp, boot files) get a journal around the swap; ax_security_init restores a lone
        // .bak after a power loss between the two renames.
        if (prot) { FsFile jf; fsFsCreateDirectory(fs, AX_DIR); fsFsDeleteFile(fs, AX_DIR "/put_journal"); size_t jl = strlen(fsp);
                    if (R_SUCCEEDED(fsFsCreateFile(fs, AX_DIR "/put_journal", jl, 0)) && R_SUCCEEDED(fsFsOpenFile(fs, AX_DIR "/put_journal", FsOpenMode_Write, &jf))) {
                        fsFileWrite(&jf, 0, fsp, jl, FsWriteOption_Flush); fsFileClose(&jf); } }
        int rr = ax_replace(fs, fsp_tmp, fsp);
        if (prot) fsFsDeleteFile(fs, AX_DIR "/put_journal");
        if (rr) { printf("ERR rename\n"); return 1; }
        char hx[65]; for (int k = 0; k < 32; k++) snprintf(hx + 2 * k, 3, "%02x", hash[k]);
        printf("OK %llu sha256=%s total_us=%llu rx_us=%llu wait_us=%llu wr_us=%llu alloc_us=%llu thread=%d\n", n, hx, (unsigned long long)ax_us(t0),
               (unsigned long long)(armTicksToNs(t_rx) / 1000), (unsigned long long)(armTicksToNs(t_wait) / 1000),
               (unsigned long long)(armTicksToNs(ax_wr_ticks) / 1000), (unsigned long long)(armTicksToNs(t_alloc) / 1000), thr);
        return 1;
    }
    if (!strcmp(c, "fileHash")) {   // fileHash <path> [<path> ...] -> "<sha256|-> <size> <path>" per path, then "END <n> us=<t>"
        if (argc < 2) { printf("ERR fileHash <path> [<path> ...]\n"); return 1; }
        FsFileSystem* fs = ax_fs();
        if (!fs || !g_cap_buf) { printf("ERR sd mount\n"); return 1; }
        u64 t0 = armGetSystemTick();
        for (int a = 1; a < argc; a++) {
            char p[FS_MAX_PATH], fsp[FS_MAX_PATH]; FsFile f; s64 sz = -1; int ok = 0; u8 h[32];
            if (ax_path(argv[a], p, sizeof p) && !ax_read_protected(argv[a])) {   // decode first, then check
                ax_fspath(p, fsp);
                if (R_SUCCEEDED(fsFsOpenFile(fs, fsp, FsOpenMode_Read, &f))) {
                    if (R_SUCCEEDED(fsFileGetSize(&f, &sz))) {
                        Sha256Context ctx; sha256ContextCreate(&ctx); s64 off = 0; ok = 1;
                        while (off < sz) {
                            u64 got = 0;
                            if (R_FAILED(fsFileRead(&f, off, g_cap_buf, CAP_SIZE, FsReadOption_None, &got)) || !got) { ok = 0; break; }
                            sha256ContextUpdate(&ctx, g_cap_buf, got); off += (s64)got; ax_wd_tick();
                        }
                        if (ok) sha256ContextGetHash(&ctx, h);
                    }
                    fsFileClose(&f);
                }
            }
            if (ok) { for (int i = 0; i < 32; i++) printf("%02x", h[i]); printf(" %lld %s\n", (long long)sz, argv[a]); }
            else printf("- -1 %s\n", argv[a]);
        }
        printf("END %d us=%llu\n", argc - 1, (unsigned long long)ax_us(t0));
        return 1;
    }
    if (!strcmp(c, "fileDel")) {
        char p[FS_MAX_PATH]; struct stat st;
        if (argc < 2 || !ax_path(argv[1], p, sizeof p)) { printf("ERR bad path\n"); return 1; }
        if (ax_protected(argv[1]) && !ax_has_force(argc, argv, 2)) { printf("ERR protected path (add force)\n"); return 1; }
        if (!ax_sd()) { printf("ERR sd mount\n"); return 1; }
        if (stat(p, &st)) { printf("ERR not found\n"); return 1; }
        if (S_ISDIR(st.st_mode)) {   // 0.5.2: empty folders only (never recursive)
            DIR* d = opendir(p); int empty = 1; struct dirent* e;
            if (!d) { printf("ERR cannot open\n"); return 1; }
            while ((e = readdir(d))) if (strcmp(e->d_name, ".") && strcmp(e->d_name, "..")) { empty = 0; break; }
            closedir(d);
            if (!empty) { printf("ERR folder not empty\n"); return 1; }
            printf(rmdir(p) ? "ERR rmdir\n" : "OK dir\n");
            return 1;
        }
        printf(remove(p) ? "ERR remove\n" : "OK\n");
        return 1;
    }
    return 0;
}
#endif
