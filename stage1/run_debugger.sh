gcc -std=c99 -O2 $(cd "$(dirname "$0")" && pwd)/debugger.c -lncurses -o stage1_debugger
./stage1_debugger $1