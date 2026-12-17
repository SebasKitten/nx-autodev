#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// nx-autodev 0.6.3: the line is tokenised in place into a fixed array. Upstream made three heap copies per command
// (line twice + argv), unchecked, before the auth check: one long line of short words exhausted the 2 MiB heap.
#define AX_MAX_ARGS 256

int parseArgs(char* argstr, int (*callback)(int, char**))
{
    static char* argv[AX_MAX_ARGS];
    int argc = 0;
    char* save = NULL;
    for (char* p = strtok_r(argstr, " \r\n", &save); p != NULL; p = strtok_r(NULL, " \r\n", &save)) {
        if (argc == AX_MAX_ARGS) { printf("ERR too many arguments (max %d)\n", AX_MAX_ARGS); return 0; }
        argv[argc++] = p;
    }
    return (*callback)(argc, argc ? argv : NULL);
}
