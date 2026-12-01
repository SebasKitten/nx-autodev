// nx-autodev overhead bench: 3 threads pinned to cores 0-2, fixed work per frame
// (ALU hash + 8 MiB memory walk), frame times in us. args: <seconds> [crash]
#include <switch.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAXF 20000
#define BUF (8u << 20)

typedef struct { int core; int secs; u32 n; u32 *ft; u64 sink; } Job;

static inline u64 now_us(void) { return armTicksToNs(armGetSystemTick()) / 1000; }

static void work(Job *j) {
    u8 *buf = malloc(BUF);
    if (!buf) return;
    memset(buf, 1, BUF);
    u64 end = now_us() + (u64)j->secs * 1000000ull, h = 1469598103934665603ull;
    while (now_us() < end && j->n < MAXF) {
        u64 t0 = now_us();
        for (u32 i = 0; i < 400000; i++) h = (h ^ i) * 1099511628211ull;     // ALU
        for (u32 r = 0; r < 2; r++)
            for (u32 o = 0; o < BUF; o += 64) h += buf[o]++;                  // DRAM (EMC)
        j->ft[j->n++] = (u32)(now_us() - t0);
    }
    j->sink = h;
    free(buf);
}

static void entry(void *a) { work((Job *)a); }

static int cmp(const void *a, const void *b) { u32 x = *(const u32 *)a, y = *(const u32 *)b; return x < y ? -1 : x > y; }

__attribute__((noinline)) static void crash_now(volatile int *p) { *p = 42; }

int main(int argc, char **argv) {
    socketInitializeDefault();
    nxlinkStdio();
    int secs = argc > 1 ? atoi(argv[1]) : 20;
    if (argc > 2 && !strcmp(argv[2], "crash")) { printf("BENCH crashing\n"); fflush(stdout); svcSleepThread(500000000); crash_now((volatile int *)0x10); }
    if (secs < 1 || secs > 120) secs = 20;
    Job jobs[3];
    Thread th[3];
    for (int c = 0; c < 3; c++) {
        jobs[c] = (Job){ .core = c, .secs = secs, .ft = malloc(MAXF * sizeof(u32)) };
        threadCreate(&th[c], entry, &jobs[c], NULL, 0x10000, 0x2C, c);
    }
    printf("BENCH start secs=%d\n", secs);
    fflush(stdout);
    for (int c = 0; c < 3; c++) threadStart(&th[c]);
    for (int c = 0; c < 3; c++) { threadWaitForExit(&th[c]); threadClose(&th[c]); }
    u64 all = 0; u32 alln = 0;
    for (int c = 0; c < 3; c++) {
        Job *j = &jobs[c];
        if (!j->n) { printf("BENCH core=%d n=0\n", c); continue; }
        u64 s = 0; for (u32 i = 0; i < j->n; i++) s += j->ft[i];
        all += s; alln += j->n;
        qsort(j->ft, j->n, sizeof(u32), cmp);
        printf("BENCH core=%d n=%u mean_us=%llu p50_us=%u p99_us=%u max_us=%u\n", c, j->n,
               (unsigned long long)(s / j->n), j->ft[j->n / 2], j->ft[(u32)(j->n * 0.99)], j->ft[j->n - 1]);
    }
    printf("BENCH total frames=%u mean_us=%llu\nBENCH done\n", alln, (unsigned long long)(alln ? all / alln : 0));
    fflush(stdout);
    svcSleepThread(300000000);
    socketExit();
    return 0;
}
