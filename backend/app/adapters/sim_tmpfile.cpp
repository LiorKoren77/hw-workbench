// Linked into every simulation. glibc's tmpfile() makes its file in /tmp whatever TMPDIR says, and a
// simulation cannot reach /tmp (services/testbench.py). Verilator's FST writer needs it: without
// this, the waveform is not complete.
#include <cstdio>
#include <cstdlib>
#include <string>
#include <unistd.h>

static FILE* in_tmpdir() {
    const char* const dir = std::getenv("TMPDIR");
    std::string name = std::string{dir ? dir : "/tmp"} + "/sim-XXXXXX";
    const int fd = mkstemp(&name[0]);
    if (fd < 0) return nullptr;
    unlink(name.c_str());
    FILE* const file = fdopen(fd, "w+b");
    if (!file) close(fd);
    return file;
}

#undef tmpfile
#undef tmpfile64
extern "C" FILE* tmpfile() { return in_tmpdir(); }
extern "C" FILE* tmpfile64() { return in_tmpdir(); }

// What a design prints goes out line by line. In blocks of 4 KB, as into any pipe, half a line of it can
// stand in front of a line of cocotb's log, and the result of that test is then not recognised.
__attribute__((constructor)) static void print_by_line() { setvbuf(stdout, nullptr, _IOLBF, 0); }
