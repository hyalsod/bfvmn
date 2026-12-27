#ifndef BFVMN_EXIT_PROTOCOL_H
#define BFVMN_EXIT_PROTOCOL_H

/*
 * The current spike DTB exposes test@100000 as the syscon target used by
 * Linux poweroff and reboot drivers.  Offset zero keeps those DTB-defined
 * values.  Offset four is a simulator-only mailbox for a panic notifier.
 *
 * Keep this header limited to integer constants so it can be included by the
 * host simulator and by the C subset compiled for the BF simulator.
 */
#define BFVMN_TEST_BASE        0x00100000u
#define BFVMN_TEST_SIZE        0x00001000u
#define BFVMN_TEST_POWEROFF    0x00005555u
#define BFVMN_TEST_REBOOT      0x00007777u

#define BFVMN_EXIT_OFFSET      4u
#define BFVMN_EXIT_PANIC       0x42465001u
#define BFVMN_EXIT_HALTED      0x42465002u

#endif
