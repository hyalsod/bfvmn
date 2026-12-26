/* boundary_bigarray.c - workspace capacity boundary: 100-int local array = 400 bytes.
 * Default 256-byte workspace: stage2 reports a static error (expected, no bad code).
 * With --ram-bytes 1024 it compiles, runs, and prints the array sum.
 */
#include "vm_stdio.h"

int main_(void) {
    int buf[100];
    for (int i = 0; i < 100; ++i) buf[i] = i;
    int s = 0;
    for (int i = 0; i < 100; ++i) s += buf[i];
    printf("array_count=100 sum=");
    vm_putdec((unsigned long)s);
    vm_putbyte('\n');
    return s;
}
