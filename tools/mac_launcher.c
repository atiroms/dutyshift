/* Main executable of dutyshift.app (built by tools/build_mac_app.py, which defines REPO, PYTHON
 * and LIBPYTHON). It runs the repo's main.py inside this very process, rather than handing over
 * to the python binary, so that macOS shows the app's own name and icon in the Dock and menu bar.
 */
#include <dlfcn.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <wchar.h>

extern char **environ;

static int fail(const char *detail, const char *path_log) {
    char message[4096];
    snprintf(message, sizeof message, "%s\n\nログ: %s", detail, path_log);
    fprintf(stderr, "%s\n", detail);
    /* osascript, since CFUserNotificationDisplayAlert returned without showing anything. */
    char *argv[] = {"osascript", "-e", "on run argv", "-e",
        "display alert \"dutyshift を起動できませんでした\" message (item 1 of argv) as critical",
        "-e", "end run", message, NULL};
    pid_t pid;
    int error = posix_spawn(&pid, "/usr/bin/osascript", NULL, NULL, argv, environ);
    if (error) fprintf(stderr, "Could not show the alert (%d)\n", error);
    else waitpid(pid, NULL, 0);
    return 1;
}

int main(void) {
    const char *home = getenv("HOME");
    char path_log[1024];

    /* No terminal here: keep output, and any traceback, of the latest run in a log file. */
    snprintf(path_log, sizeof path_log, "%s/Library/Logs", home ? home : "/tmp");
    mkdir(path_log, 0755);
    snprintf(path_log, sizeof path_log, "%s/Library/Logs/dutyshift.log", home ? home : "/tmp");
    if (freopen(path_log, "w", stdout)) dup2(fileno(stdout), STDERR_FILENO);

    /* Apps opened from Finder get no locale; Python would fall back to ASCII for text files. */
    setenv("LANG", "ja_JP.UTF-8", 0);
    setenv("PYTHONUNBUFFERED", "1", 1);

    if (chdir(REPO) != 0 || access("main.py", R_OK) != 0)
        return fail("プログラムのフォルダを読み込めません（移動した場合は作り直してください）:\n" REPO, path_log);

    void *lib = dlopen(LIBPYTHON, RTLD_NOW | RTLD_GLOBAL);
    if (!lib) {
        fprintf(stderr, "%s\n", dlerror());
        return fail("Python 環境が見つかりません:\n" PYTHON, path_log);
    }
    void (*set_program_name)(const wchar_t *) =
        (void (*)(const wchar_t *))dlsym(lib, "Py_SetProgramName");
    int (*py_main)(int, wchar_t **) = (int (*)(int, wchar_t **))dlsym(lib, "Py_Main");
    if (!set_program_name || !py_main)
        return fail("Python ライブラリを利用できません:\n" LIBPYTHON, path_log);

    /* Makes Python find its own environment (standard library, site-packages). */
    set_program_name(L"" PYTHON);
    wchar_t *argv[] = {L"" PYTHON, L"" REPO "/main.py", NULL};

    /* A normal quit raises SystemExit and never returns here; an uncaught error returns 1. */
    if (py_main(2, argv) != 0)
        return fail("起動中にエラーが発生しました。詳しくはログの末尾を確認してください。", path_log);
    return 0;
}
