// reboot_core.h - reboot logic of the nx-autodev sysmodule
// ("rebootTo" command, no applet launch needed). Nothing on the SD is modified except the
// optional sdmc:/config/nx-autodev/unlock_once flag. Caller must have fsdevMountSdmc()'d. Formats follow hekate's public source (boot config ini, RTC reboot reason).
#ifndef REBOOT_CORE_H
#define REBOOT_CORE_H
#include <switch.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <dirent.h>
#include <sys/stat.h>

#define HK_BOOT_CFG_OFF   0x94u
#define HK_BOOT_CFG_SIZE  0x84u
#define HK_IPL_VER_OFF    (HK_BOOT_CFG_OFF + HK_BOOT_CFG_SIZE)   // 0x118
#define HK_IPL_MAGIC      0x43544349u                              // 'ICTC'
#define HK_BOOT_CFG_AUTOBOOT_EN 0x01u
#define IRAM_PAYLOAD_MAX  0x24000u
// ---------------------------------------------------------------- listentries + kip guard
// Walks the boot entries of one list in hekate's order. list 0 = hekate_ipl.ini, list 1 = ini/*.ini (alphabetical, numbering
// continues per list; ini/ numbering is an assumption). For every entry prints its body (list mode) or, when idx == want, records
// whether a kip1= line matches `match` (case-insensitive substring).
typedef struct { int found; int has_kip; int kip_ok; int nand; int stock; char kipline[256]; char kips[160]; char name[96]; } Sel;   // nand: -1 = follows emummc.ini, 0 = forced sysMMC, 1 = forced emuMMC
static const char* ci_strstr(const char* h, const char* n) {
    size_t nl = strlen(n);
    for (; *h; h++) if (!strncasecmp(h, n, nl)) return h;
    return NULL;
}
static void walk_ini(const char* path, int* idx, int want, const char* match, Sel* sel, int print) {
    FILE* f = fopen(path, "r");
    if (!f) { if (print) printf("[reboot] %s: not found\n", path); return; }
    if (print) printf("[reboot] %s\n", path);
    char ln[512]; int in_entry = 0, shown = 0, cur = 0;
    while (fgets(ln, sizeof ln, f)) {
        size_t l = strlen(ln); while (l && (ln[l - 1] == '\n' || ln[l - 1] == '\r' || ln[l - 1] == ' ')) ln[--l] = 0;
        if (ln[0] == '[') {
            in_entry = 0; shown = 0;
            char* e = strchr(ln, ']'); if (!e) continue;
            *e = 0;
            if (!strcasecmp(ln + 1, "config")) { if (print) printf("    [config]            (not an entry)\n"); continue; }
            cur = ++*idx; in_entry = 1;
            if (print) printf("    entry %-3d [%s]\n", cur, ln + 1);
            if (cur == want) { sel->found = 1; snprintf(sel->name, sizeof sel->name, "%s", ln + 1); }
            continue;
        }
        if (!in_entry || !ln[0] || ln[0] == '#' || ln[0] == ';') continue;
        if (print && shown++ < 40) printf("        %s\n", ln);
        if (cur == want && !strncasecmp(ln, "emummcforce=", 12) && atoi(ln + 12)) sel->nand = 1;
        if (cur == want && !strncasecmp(ln, "emummc_force_disable=", 21) && atoi(ln + 21)) sel->nand = 0;
        if (cur == want && !strncasecmp(ln, "stock=", 6) && atoi(ln + 6)) sel->stock = 1;
        if (cur == want && !strncasecmp(ln, "kip1=", 5)) {
            sel->has_kip = 1;
            { const char* b = strrchr(ln + 5, '/'); b = b ? b + 1 : ln + 5; size_t k = strlen(sel->kips);
              if (k + strlen(b) + 2 < sizeof sel->kips) snprintf(sel->kips + k, sizeof sel->kips - k, "%s%s", k ? "," : "", b); }
            if (!match || !*match) continue;
            if (ci_strstr(ln + 5, match)) { sel->kip_ok = 1; snprintf(sel->kipline, sizeof sel->kipline, "%.250s", ln); }
            else if (!sel->kipline[0]) snprintf(sel->kipline, sizeof sel->kipline, "%.250s", ln);
        }
    }
    fclose(f);
}
static void walk_list(int list, int want, const char* match, Sel* sel, int print) {
    int idx = 0; sel->nand = -1;
    if (list == 0) { walk_ini("sdmc:/bootloader/hekate_ipl.ini", &idx, want, match, sel, print); return; }
    DIR* d = opendir("sdmc:/bootloader/ini");
    if (!d) { if (print) printf("[reboot] sdmc:/bootloader/ini: not found\n"); return; }
    char names[64][128]; int n = 0;
    struct dirent* de;
    while ((de = readdir(d)) && n < 64) {
        size_t l = strlen(de->d_name);
        if (l > 4 && !strcasecmp(de->d_name + l - 4, ".ini")) snprintf(names[n++], 128, "%.127s", de->d_name);
    }
    closedir(d);
    for (int a = 0; a < n; a++) for (int b = a + 1; b < n; b++) if (strcasecmp(names[a], names[b]) > 0) { char t[128]; memcpy(t, names[a], 128); memcpy(names[a], names[b], 128); memcpy(names[b], t, 128); }
    for (int i = 0; i < n; i++) { char p[300]; snprintf(p, sizeof p, "sdmc:/bootloader/ini/%.128s", names[i]); walk_ini(p, &idx, want, match, sel, print); }
}
__attribute__((unused)) static void do_list(const char* match) {
    Sel s; memset(&s, 0, sizeof s);
    walk_list(0, -1, match, &s, 1);
    printf("[reboot] entries above = autoboot_list 0 (list=0), 1-based in file order; a kip entry passes the guard when a kip1= line contains \"%s\"\n", match);
    walk_list(1, -1, match, &s, 1);
    printf("[reboot] ini/ entries above = autoboot_list 1 (list=1); numbering order is an assumption, confirm on the device\n");
}
// Guard: the entry must be a kip entry (kip1= line containing `match`). Returns 1 = ok. On refusal prints why.

// ---------------------------------------------------------------- 0.4.2 planner: NAND mode, reboot chain
static int emummc_ini_enabled(void) {   // sdmc:/emummc/emummc.ini [emummc] enabled=<n>: what hekate / fusee boot when an entry does not force it
    FILE* f = fopen("sdmc:/emummc/emummc.ini", "r"); if (!f) return 0;
    char ln[160]; int in = 0, en = 0;
    while (fgets(ln, sizeof ln, f)) {
        if (ln[0] == '[') { in = !strncasecmp(ln, "[emummc]", 8); continue; }
        if (in && !strncasecmp(ln, "enabled=", 8)) en = atoi(ln + 8) != 0;
    }
    fclose(f); return en;
}
static int current_nand(void) {   // Atmosphere exosphere config item 65007 (ExosphereEmummcType): 0 = sysMMC; -1 = unreadable
    u64 v = 0; if (R_FAILED(splInitialize())) return -1;
    Result rc = splGetConfig((SplConfigItem)65007, &v); splExit();
    return R_FAILED(rc) ? -1 : (v != 0);
}
static int entry_nand(const Sel* s) { return s->nand >= 0 ? s->nand : (s->stock ? 0 : emummc_ini_enabled()); }
static const char* nand_name(int n) { return n < 0 ? "?" : n ? "emu" : "sys"; }
static int reboot_payload_kind(void) {   // atmosphere/reboot_payload.bin: 0 none, 1 hekate, 2 other (e.g. fusee)
    FILE* f = fopen("sdmc:/atmosphere/reboot_payload.bin", "rb"); if (!f) return 0;
    u8 b[HK_IPL_VER_OFF + 4]; size_t n = fread(b, 1, sizeof b, f); fclose(f);
    if (n < sizeof b) return 2;
    u32 m; memcpy(&m, b + HK_IPL_VER_OFF, 4); return m == HK_IPL_MAGIC ? 1 : 2;
}
static void reboot_function(char* out, size_t n) {   // atmosphere/config/system_settings.ini power_menu_reboot_function (default payload)
    snprintf(out, n, "payload");
    FILE* f = fopen("sdmc:/atmosphere/config/system_settings.ini", "r"); if (!f) return;
    char ln[200];
    while (fgets(ln, sizeof ln, f)) {
        char* p = ln; while (*p == ' ' || *p == '\t') p++;
        if (*p == ';' || *p == '#' || strncasecmp(p, "power_menu_reboot_function", 26)) continue;
        char* v = strchr(p, '!'); if (!v) v = strchr(p, '='); if (!v) continue; v++;
        while (*v == ' ') v++;
        size_t k = 0; while (v[k] && v[k] != '\r' && v[k] != '\n' && v[k] != ' ' && k + 1 < n) { out[k] = v[k]; k++; } out[k] = 0;
    }
    fclose(f);
}
static int detect_erista(int* ok) {
    u64 t = 0; Result rc = splInitialize();
    if (R_SUCCEEDED(rc)) { rc = splGetConfig(SplConfigItem_HardwareType, &t); splExit(); }
    *ok = R_SUCCEEDED(rc); return t <= 1;   // SplHardwareType: Icosa 0, Copper 1 = Erista; Hoag 2, Iowa 3, Calcio 4, Aula 5 = Mariko
}
static int hekate_autoboot(int* ab, int* abl);
// bootInfo: everything a setup tool needs to pick a reboot entry, machine readable
static void boot_info(void) {
    int ok, erista = detect_erista(&ok), ab = 0, abl = 0; char fn[32]; reboot_function(fn, sizeof fn);
    if (!hekate_autoboot(&ab, &abl)) ab = -1;
    static const char* const rp[] = { "none", "hekate", "other" };
    printf("BOOT hw=%s mode=%s autoboot=%d autoboot_list=%d reboot_payload=%s reboot_fn=%s emummc_ini=%d\n", ok ? (erista ? "erista" : "mariko") : "?",
           nand_name(current_nand()), ab, abl, rp[reboot_payload_kind()], fn, emummc_ini_enabled());
    int n = 0;
    for (int list = 0; list < 2; list++)
        for (int e = 1; e <= 32; e++) {
            Sel s; memset(&s, 0, sizeof s); walk_list(list, e, "", &s, 0);
            if (!s.found) break;
            printf("ENTRY list=%d n=%d nand=%s forced=%d stock=%d kips=%s name=%s\n", list, e, nand_name(entry_nand(&s)), s.nand >= 0, s.stock, s.kips[0] ? s.kips : "-", s.name);
            n++;
        }
    printf("END %d\n", n);
}

// ---------------------------------------------------------------- Erista: payload patch
static Service g_bpcams;
static Result ams_bpc_set_reboot_payload(const void* buf, size_t size) {
    Result rc = smGetService(&g_bpcams, "bpc:ams");
    if (R_FAILED(rc)) return rc;
    rc = serviceDispatch(&g_bpcams, 65001, .buffer_attrs = { SfBufferAttr_HipcMapAlias | SfBufferAttr_In }, .buffers = { { buf, size } });
    serviceClose(&g_bpcams);
    return rc;
}
static int load_payload(u8* buf) {
    static const char* paths[] = { "sdmc:/bootloader/update.bin", "sdmc:/atmosphere/reboot_payload.bin" };
    for (unsigned i = 0; i < 2; i++) {
        FILE* f = fopen(paths[i], "rb");
        if (!f) continue;
        memset(buf, 0xFF, IRAM_PAYLOAD_MAX);
        size_t n = fread(buf, 1, IRAM_PAYLOAD_MAX, f);
        fclose(f);
        u32 magic; memcpy(&magic, buf + HK_IPL_VER_OFF, 4);
        printf("[reboot] payload %s: %u bytes, magic@0x%x = 0x%08x %s\n", paths[i], (unsigned)n, (unsigned)HK_IPL_VER_OFF, (unsigned)magic,
               magic == HK_IPL_MAGIC ? "(hekate)" : "(NOT hekate, skipped)");
        if (n >= HK_IPL_VER_OFF + 8 && magic == HK_IPL_MAGIC) return 1;
    }
    return 0;
}

// ---------------------------------------------------------------- Mariko: RTC reboot reason
static bool i2c_send_byte(I2cSession* s, u8 reg, u8 val) { u8 b[2] = { reg, val }; return R_SUCCEEDED(i2csessionSendAuto(s, b, 2, I2cTransactionOption_All)); }
static bool i2c_recv_byte(I2cSession* s, u8 reg, u8* out) {
    return R_SUCCEEDED(i2csessionSendAuto(s, &reg, 1, I2cTransactionOption_All)) && R_SUCCEEDED(i2csessionReceiveAuto(s, out, 1, I2cTransactionOption_All));
}
#define RTC_UPDATE0 0x04
#define RTC_WRITE_UPDATE 0x01
#define RTC_READ_UPDATE 0x10
#define RTC_ALARM1_SEC 0x0E
#define RTC_ALARM1_WEEKDAY 0x11
#define RTC_ALARM1_YEAR 0x13
#define RTC_ALARM2_WEEKDAY 0x18
#define RTC_ALARM2_YEAR 0x1A
#define RTC_RR_MAGIC 0x77
static bool rtc_stop_alarm(I2cSession* s) {
    if (!i2c_send_byte(s, RTC_UPDATE0, RTC_READ_UPDATE)) return false;
    svcSleepThread(16000000ull);
    for (int i = 0; i < 14; i++) {   // ALARM1_SEC..ALARM2_DATE, clear the enable bit (BIT(7)); Horizon uses ALARM2
        u8 v; if (!i2c_recv_byte(s, RTC_ALARM1_SEC + i, &v)) return false;
        v &= (u8)~0x80;
        if (!i2c_send_byte(s, RTC_ALARM1_SEC + i, v)) return false;
    }
    if (!i2c_send_byte(s, RTC_UPDATE0, RTC_WRITE_UPDATE)) return false;
    svcSleepThread(16000000ull);
    return true;
}
static bool rtc_set_reason(I2cSession* s, u8 val1, u8 val2) {
    bool ok = rtc_stop_alarm(s) && i2c_send_byte(s, RTC_ALARM1_YEAR, val1) && i2c_send_byte(s, RTC_ALARM2_YEAR, val2) &&
              i2c_send_byte(s, RTC_ALARM1_WEEKDAY, RTC_RR_MAGIC) && i2c_send_byte(s, RTC_ALARM2_WEEKDAY, RTC_RR_MAGIC) &&
              i2c_send_byte(s, RTC_UPDATE0, RTC_WRITE_UPDATE);
    svcSleepThread(16000000ull);
    return ok;
}
static bool rtc_verify(I2cSession* s, u8 val1, u8 val2) {
    if (!i2c_send_byte(s, RTC_UPDATE0, RTC_READ_UPDATE)) return false;
    svcSleepThread(16000000ull);
    u8 v1, v2, m1, m2;
    if (!i2c_recv_byte(s, RTC_ALARM1_YEAR, &v1) || !i2c_recv_byte(s, RTC_ALARM2_YEAR, &v2) ||
        !i2c_recv_byte(s, RTC_ALARM1_WEEKDAY, &m1) || !i2c_recv_byte(s, RTC_ALARM2_WEEKDAY, &m2)) return false;
    printf("[reboot] RTC readback: year1=0x%02x year2=0x%02x magic=0x%02x/0x%02x\n", v1, v2, m1, m2);
    return m1 == RTC_RR_MAGIC && m2 == RTC_RR_MAGIC && v1 == val1 && v2 == val2;
}


// unlock-once flag: the nx-autodev sysmodule presses A on the HOME lock screen once after the next boot
// when sdmc:/config/nx-autodev/unlock_once exists (it deletes the flag first). Written only when every reboot check has passed.
static void write_unlock_flag(int nounlock) {
    if (nounlock) { printf("[reboot] nounlock=1: no unlock_once flag\n"); return; }
    mkdir("sdmc:/config", 0777); mkdir("sdmc:/config/nx-autodev", 0777);
    FILE* f = fopen("sdmc:/config/nx-autodev/unlock_once", "w");
    if (!f) { printf("[reboot] unlock_once flag: cannot create (continuing)\n"); return; }
    fputs("max=3\n", f); fclose(f);
    printf("[reboot] unlock_once flag written\n");
}

// hekate's own default boot (bootloader/hekate_ipl.ini [config] autoboot= / autoboot_list=): when it already is the wanted entry, a plain reboot lands there
// and no payload patch (bpc:ams SetRebootPayload) is needed. 1 = parsed, 0 = file / keys missing.
static int hekate_autoboot(int* ab, int* abl) {
    FILE* f = fopen("sdmc:/bootloader/hekate_ipl.ini", "r");
    if (!f) return 0;
    char ln[256]; int in_cfg = 0, got = 0; *ab = 0; *abl = 0;
    while (fgets(ln, sizeof ln, f)) {
        size_t l = strlen(ln); while (l && (ln[l - 1] == '\n' || ln[l - 1] == '\r' || ln[l - 1] == ' ')) ln[--l] = 0;
        if (ln[0] == '[') { in_cfg = !strncasecmp(ln, "[config]", 8); continue; }
        if (!in_cfg) continue;
        if (!strncasecmp(ln, "autoboot=", 9)) { *ab = atoi(ln + 9); got |= 1; }
        else if (!strncasecmp(ln, "autoboot_list=", 14)) { *abl = atoi(ln + 14); got |= 2; }
    }
    fclose(f);
    return (got & 1) != 0;
}

// Plain reboot WITHOUT bpc:ams: spsmShutdown(true) (verified to reboot a Mariko), then bpcRebootSystem if the console is still up after 3 s.
// The bpc:ams SetRebootPayload route hung the process on the Erista (seen repeatedly, also from rebootTo: the sysmodule died inside the call, no crash report).
static void plain_reboot(void) {
    Result src = spsmInitialize(); printf("[reboot] spsmInitialize rc=0x%x\n", (unsigned)src); fflush(stdout);
    if (R_SUCCEEDED(src)) { src = spsmShutdown(true); printf("[reboot] spsmShutdown returned rc=0x%x\n", (unsigned)src); fflush(stdout); }
    svcSleepThread(3000000000ull);
    Result brc = bpcInitialize(); printf("[reboot] bpcInitialize rc=0x%x\n", (unsigned)brc); fflush(stdout);
    if (R_SUCCEEDED(brc)) { brc = bpcRebootSystem(); printf("[reboot] bpcRebootSystem returned rc=0x%x\n", (unsigned)brc); fflush(stdout); }
}

// Returns 0 = nothing rebooted (dry run or a refusal / failure, the reason is printed), 1 = the reboot call was issued but this process still runs
// (the caller should wait; the console did not reboot). hw: "erista" / "mariko" / NULL = detect. entry 0 = plain reboot into hekate's autoboot entry.
// allow_payload: Erista only, entry differs from hekate's autoboot: use the (known-hanging) bpc:ams payload route instead of refusing.
static int reboot_run(int entry, int list, const char* kmatch, int dry, const char* hw, int nounlock, int allow_payload, int nandany, int chainok) {
    // 0.6.3: detection first; the client's hw= is only a fallback (hw=mariko on an Erista skipped the chain guard)
    int hw_ok; bool erista = detect_erista(&hw_ok);
    if (hw_ok) {
        printf("[reboot] hardware: %s\n", erista ? "Erista (T210)" : "Mariko (T210B01)");
        if (hw && *hw && (strcmp(hw, "erista") == 0) != erista) printf("[reboot] note: hw=%s ignored\n", hw);
    } else if (hw && *hw) { erista = !strcmp(hw, "erista"); printf("[reboot] hardware unreadable, using hw=%s\n", hw); }
    else { printf("[reboot] hardware type unreadable, aborting (no reboot)\n"); return 0; }
    printf("[reboot] plan: entry=%d list=%d %s%s\n", entry, list, erista ? "erista" : "mariko", dry ? " DRY" : "");
    // 0.4.2: entry 0 = 'boot the way it booted': hekate's autoboot entry (or Atmosphere directly from a non-hekate reboot payload).
    int ab = 0, abl = 0, has_ab = hekate_autoboot(&ab, &abl) && ab > 0;
    int te = entry, tl = list;
    if (entry <= 0 && has_ab) { te = ab; tl = abl; printf("[reboot] entry 0 -> hekate autoboot entry %d list %d\n", te, tl); }
    Sel s; memset(&s, 0, sizeof s); s.nand = -1;
    if (te > 0) {
        walk_list(tl, te, kmatch, &s, 0);
        if (!s.found) { printf("[reboot] GUARD: entry %d (list %d) not found in the hekate ini, refusing\n", te, tl); return 0; }
        printf("[reboot] target [%s] kips=%s%s\n", s.name, s.kips[0] ? s.kips : "-", s.stock ? " stock=1" : "");
        if (s.stock) { printf("[reboot] GUARD: entry %d boots stock firmware (no CFW, no remote access afterwards), refusing\n", te); return 0; }
    }
    // NAND guard: never switch between sysMMC and emuMMC by accident (automatic, no configuration)
    int cur = current_nand(), tn = te > 0 ? entry_nand(&s) : emummc_ini_enabled();
    printf("[reboot] NAND: running %sMMC, target %sMMC\n", nand_name(cur), nand_name(tn));
    if (cur >= 0 && tn != cur && !nandany) { printf("[reboot] GUARD: the reboot would switch from %sMMC to %sMMC, refusing (nandany to allow)\n", nand_name(cur), nand_name(tn)); return 0; }
    if (cur < 0) printf("[reboot] NAND mode unreadable: guard skipped\n");
    // kip guard: opt-in (kipmatch=<s>), e.g. to make sure an overclock kip is loaded again
    if (kmatch && *kmatch) {
        if (te <= 0) { printf("[reboot] GUARD: kipmatch=%s needs a known target entry (hekate autoboot or entry=<n>), refusing\n", kmatch); return 0; }
        if (!s.kip_ok) { printf("[reboot] GUARD: entry %d [%s] loads no kip containing \"%s\" (kips: %s), refusing\n", te, s.name, kmatch, s.kips[0] ? s.kips : "none"); return 0; }
        printf("[reboot] kip guard ok: %s\n", s.kipline);
    }
    printf("[reboot] GUARD ok\n");
    if (erista && !chainok) {   // without a modchip only Atmosphere's reboot-to-payload brings the console back into CFW
        char fn[32]; reboot_function(fn, sizeof fn); int rpk = reboot_payload_kind();
        if (strcasecmp(fn, "payload")) { printf("[reboot] CHAIN: power_menu_reboot_function=%s: a reboot would not come back into CFW (needs 'payload'), refusing (chainok if a modchip boots it)\n", fn); return 0; }
        if (!rpk) { printf("[reboot] CHAIN: no atmosphere/reboot_payload.bin: a reboot would boot stock firmware, refusing (chainok if a modchip boots it)\n"); return 0; }
        if (rpk == 1 && entry <= 0 && !has_ab) { printf("[reboot] CHAIN: reboot payload is hekate without an autoboot entry: it would stop in the hekate menu, refusing (set autoboot or pass entry=<n>)\n"); return 0; }
        printf("[reboot] CHAIN ok: reboot payload %s, power_menu_reboot_function=%s\n", rpk == 1 ? "hekate" : "other", fn);
    }
    if (erista) {
        int via_payload = 0;
        if (entry > 0) {
            int ab = 0, abl = 0;
            if (hekate_autoboot(&ab, &abl) && ab == entry && abl == list) printf("[reboot] hekate autoboots entry %d list %d: plain reboot, no payload patch\n", entry, list);
            else if (allow_payload) { via_payload = 1; printf("[reboot] hekate autoboot is %d/%d, wanted %d/%d: payload route (payload=1)\n", ab, abl, entry, list); }
            else { printf("[reboot] hekate autoboot is %d/%d but %d/%d was asked: needs the bpc:ams payload route (hangs on the Erista), not used; aborting (pass payload=1 to force)\n", ab, abl, entry, list); return 0; }
        } else printf("[reboot] plain reboot\n");
        if (!via_payload) {
            if (dry) { printf("[reboot] dry: not rebooting\n"); return 0; }
            write_unlock_flag(nounlock);
            printf("[reboot] rebooting\n"); fflush(stdout); fsdevUnmountAll();
            plain_reboot();
            return 1;
        }
        u8* buf = (u8*)aligned_alloc(0x1000, IRAM_PAYLOAD_MAX);   // page aligned for the HipcMapAlias buffer; heap only during the command
        if (!buf) { printf("[reboot] out of memory for the %u-byte payload buffer, aborting\n", (unsigned)IRAM_PAYLOAD_MAX); return 0; }
        if (!load_payload(buf)) { printf("[reboot] no hekate payload found, aborting (no reboot)\n"); free(buf); return 0; }
        memset(buf + HK_BOOT_CFG_OFF, 0, HK_BOOT_CFG_SIZE);
        buf[HK_BOOT_CFG_OFF + 0] = HK_BOOT_CFG_AUTOBOOT_EN;   // boot_cfg
        buf[HK_BOOT_CFG_OFF + 1] = (u8)entry;                 // autoboot
        buf[HK_BOOT_CFG_OFF + 2] = (u8)list;                  // autoboot_list
        printf("[reboot] patched boot_cfg @0x%x: boot_cfg=01 autoboot=%u autoboot_list=%u\n", (unsigned)HK_BOOT_CFG_OFF, entry, list);
        if (dry) { printf("[reboot] dry: not sending payload / rebooting\n"); free(buf); return 0; }
        Result rc = ams_bpc_set_reboot_payload(buf, IRAM_PAYLOAD_MAX);
        free(buf);
        if (R_FAILED(rc)) { printf("[reboot] bpc:ams SetRebootPayload failed rc=0x%x, aborting (no reboot)\n", (unsigned)rc); return 0; }
        printf("[reboot] payload set, rebooting\n");
        write_unlock_flag(nounlock);
        fflush(stdout); fsdevUnmountAll();
        plain_reboot();
        return 1;
    }
    // Plain reboot when hekate autoboots the target anyway (the modchip starts hekate, hekate its autoboot entry): entry 0, or
    // (0.4.5) an entry that IS the autoboot entry. No RTC reboot-reason write is needed then.
    int is_ab = has_ab && entry == ab && list == abl;
    if (entry <= 0 || is_ab) {
        if (!has_ab) { printf("[reboot] Mariko: hekate has no autoboot entry, a plain reboot would stop in its menu; pass entry=<n> (see swkit setup), aborting\n"); return 0; }
        if (is_ab) printf("[reboot] hekate autoboots entry %d list %d: plain reboot, no RTC reason write\n", entry, list);
        if (dry) { printf("[reboot] dry: not rebooting\n"); return 0; }
        write_unlock_flag(nounlock);
        printf("[reboot] plain reboot (hekate autoboot)\n"); fflush(stdout); fsdevUnmountAll();
        plain_reboot();
        return 1;
    }
    // Mariko
    if (entry > 15) { printf("[reboot] RTC reason holds a 4-bit entry (<= 15), aborting\n"); return 0; }
    u16 rr = (u16)(1u /*REBOOT_REASON_SELF*/ | ((u32)entry << 4) | ((u32)list << 8));
    u8 val1 = rr & 0x3F, val2 = (rr >> 6) & 0x3F;   // rtc_rr_encoded_t val1:6 val2:6 (GCC LSB-first layout)
    printf("[reboot] RTC reason 0x%04x -> year1=0x%02x year2=0x%02x\n", rr, val1, val2);
    if (dry) { printf("[reboot] dry: not writing RTC / rebooting\n"); return 0; }
    Result rc = i2cInitialize();
    if (R_FAILED(rc)) { printf("[reboot] i2cInitialize rc=0x%x, aborting\n", (unsigned)rc); return 0; }
    I2cSession is;
    rc = i2cOpenSession(&is, I2cDevice_Max77620Rtc);
    if (R_FAILED(rc)) { printf("[reboot] i2cOpenSession rc=0x%x, aborting\n", (unsigned)rc); i2cExit(); return 0; }
    bool ok = false;
    for (int a = 0; a < 3 && !ok; a++) ok = rtc_set_reason(&is, val1, val2) && rtc_verify(&is, val1, val2);
    i2csessionClose(&is); i2cExit();
    if (!ok) { printf("[reboot] RTC write/verify failed, aborting (no reboot)\n"); return 0; }
    printf("[reboot] RTC reason set + verified, rebooting\n");
    write_unlock_flag(nounlock);
    fflush(stdout); fsdevUnmountAll();
    { Result src = spsmInitialize(); printf("[reboot] spsmInitialize rc=0x%x\n", (unsigned)src); fflush(stdout); if (R_SUCCEEDED(src)) { src = spsmShutdown(true); printf("[reboot] spsmShutdown returned rc=0x%x\n", (unsigned)src); fflush(stdout); } }
    return 1;
}
#endif