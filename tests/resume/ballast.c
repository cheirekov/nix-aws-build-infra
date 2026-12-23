// Occupies guest memory with random pages and checks every one of them at the end.
// Usage: ballast NAME MIB REWRITE_MIB_PER_SECOND. SIGTERM starts the final check.
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

enum { WORDS = 512, PAGES_PER_MIB = 256 };
static volatile sig_atomic_t finished;
static void finish(int number) { (void)number; finished = 1; }

static uint64_t next(uint64_t *state) {
    uint64_t z = (*state += 0x9e3779b97f4a7c15);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9;
    z = (z ^ (z >> 27)) * 0x94d049bb133111eb;
    return z ^ (z >> 31);
}
static void fill(uint64_t *page, uint64_t index, uint32_t generation) {
    uint64_t state = index << 32 | generation;
    for (int i = 0; i < WORDS; i++) page[i] = next(&state);
}
static int damaged(const uint64_t *page, uint64_t index, uint32_t generation) {
    uint64_t state = index << 32 | generation, difference = 0;
    for (int i = 0; i < WORDS; i++) difference |= page[i] ^ next(&state);
    return difference != 0;
}
static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    uint64_t pages = strtoull(argv[2], 0, 10) * PAGES_PER_MIB, rate = strtoull(argv[3], 0, 10);
    uint64_t *memory = mmap(0, pages * 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    uint32_t *generation = calloc(pages, sizeof *generation);
    if (!pages || memory == MAP_FAILED || !generation) return 2;
    signal(SIGTERM, finish);
    for (uint64_t i = 0; i < pages; i++) fill(memory + i * WORDS, i, 0);
    printf("WORK memory %s ready MiB=%s\n", argv[1], argv[2]);
    fflush(stdout);
    uint64_t rewritten = 0, bad = 0;
    double begin = now();
    while (!finished) {
        if (!rate) { sleep(1); continue; }
        for (int n = 0; n < PAGES_PER_MIB; n++, rewritten++) {
            uint64_t i = rewritten % pages;
            bad += damaged(memory + i * WORDS, i, generation[i]);
            fill(memory + i * WORDS, i, ++generation[i]);
        }
        double ahead = (double)rewritten / PAGES_PER_MIB / rate - (now() - begin);
        if (ahead > 0) usleep(ahead * 1e6);
    }
    for (uint64_t i = 0; i < pages; i++) bad += damaged(memory + i * WORDS, i, generation[i]);
    printf("WORK memory %s checked pages=%lu rewritten=%lu bad=%lu\n", argv[1], pages, rewritten, bad);
    return bad != 0;
}
