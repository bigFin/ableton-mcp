#define UNICODE
#define _UNICODE
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_DIALOGS 32

typedef struct {
    HWND hwnd;
    char cls[256];
    char title[512];
} WindowInfo;

typedef struct {
    HWND main_hwnd;
    int main_count;
    DWORD live_pid;
    WindowInfo dialogs[MAX_DIALOGS];
    int dialog_count;
} EnumCtx;

static void print_json_str(const char *s) {
    putchar('"');
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') {
            putchar('\\');
            putchar(c);
        } else if (c < 0x20) {
            printf("\\u%04x", c);
        } else {
            putchar(c);
        }
    }
    putchar('"');
}

static void wide_to_utf8(const WCHAR *w, char *out, int out_sz) {
    int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, out, out_sz, NULL, NULL);
    if (n <= 0 && out_sz > 0) out[0] = '\0';
}

static void get_title_utf8(HWND hwnd, char *out, int out_sz) {
    WCHAR wtitle[512] = {0};
    GetWindowTextW(hwnd, wtitle, 511);
    wide_to_utf8(wtitle, out, out_sz);
}

static void get_class_utf8(HWND hwnd, char *out, int out_sz) {
    WCHAR wcls[256] = {0};
    GetClassNameW(hwnd, wcls, 255);
    wide_to_utf8(wcls, out, out_sz);
}

static int parse_live_title(const char *title, char *set_name, int set_sz, int *dirty, int *is_untitled) {
    *dirty = 0;
    *is_untitled = 0;
    if (set_sz > 0) set_name[0] = '\0';

    const char *sep = strstr(title, " - Ableton Live");
    if (!sep || sep == title) return 0;

    size_t len = (size_t)(sep - title);
    if (len > 0 && title[len - 1] == '*') {
        *dirty = 1;
        len--;
    }
    if (len == 0 || (int)len >= set_sz) return 0;
    memcpy(set_name, title, len);
    set_name[len] = '\0';

    if (_stricmp(set_name, "Untitled") == 0) {
        *is_untitled = 1;
    }
    return 1;
}

static BOOL CALLBACK enum_main_cb(HWND hwnd, LPARAM lParam) {
    EnumCtx *ctx = (EnumCtx *)lParam;
    if (!IsWindowVisible(hwnd)) return TRUE;
    char cls[256] = {0};
    get_class_utf8(hwnd, cls, sizeof(cls));
    if (strcmp(cls, "Ableton Live Window Class") != 0) return TRUE;

    char title[512] = {0};
    get_title_utf8(hwnd, title, sizeof(title));
    if (strstr(title, "Ableton Live") == NULL) return TRUE;

    ctx->main_count++;
    if (!ctx->main_hwnd) {
        ctx->main_hwnd = hwnd;
        GetWindowThreadProcessId(hwnd, &ctx->live_pid);
    }
    return TRUE;
}

static BOOL CALLBACK enum_dialogs_cb(HWND hwnd, LPARAM lParam) {
    EnumCtx *ctx = (EnumCtx *)lParam;
    if (hwnd == ctx->main_hwnd || !IsWindowVisible(hwnd)) return TRUE;
    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);
    if (pid != ctx->live_pid) return TRUE;

    char cls[256] = {0};
    char title[512] = {0};
    get_class_utf8(hwnd, cls, sizeof(cls));
    get_title_utf8(hwnd, title, sizeof(title));

    /* Ignore hidden/helper windows with empty title and non-dialog class. */
    if (title[0] == '\0' && strcmp(cls, "#32770") != 0) return TRUE;

    if (ctx->dialog_count < MAX_DIALOGS) {
        WindowInfo *w = &ctx->dialogs[ctx->dialog_count++];
        w->hwnd = hwnd;
        strncpy(w->cls, cls, sizeof(w->cls) - 1);
        strncpy(w->title, title, sizeof(w->title) - 1);
    }
    return TRUE;
}

static void collect_dialogs(EnumCtx *ctx) {
    ctx->dialog_count = 0;
    if (ctx->live_pid != 0) {
        EnumWindows(enum_dialogs_cb, (LPARAM)ctx);
    }
}

static int collect_active_modifiers(const char **out, int max_out) {
    static const struct { int vk; const char *name; } keys[] = {
        {VK_SHIFT, "shift"},
        {VK_CONTROL, "ctrl"},
        {VK_MENU, "alt"},
        {VK_LWIN, "lwin"},
        {VK_RWIN, "rwin"},
        {VK_LBUTTON, "mouse_left"},
        {VK_RBUTTON, "mouse_right"},
    };
    int n = 0;
    for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]) && n < max_out; i++) {
        if (GetAsyncKeyState(keys[i].vk) & 0x8000) {
            out[n++] = keys[i].name;
        }
    }
    return n;
}

static void print_dialogs_json(const EnumCtx *ctx) {
    putchar('[');
    for (int i = 0; i < ctx->dialog_count; i++) {
        if (i > 0) putchar(',');
        printf("{\"hwnd\":\"0x%p\",\"class\":", (void *)ctx->dialogs[i].hwnd);
        print_json_str(ctx->dialogs[i].cls);
        printf(",\"title\":");
        print_json_str(ctx->dialogs[i].title);
        putchar('}');
    }
    putchar(']');
}

static void print_modifiers_json(const char **mods, int count) {
    putchar('[');
    for (int i = 0; i < count; i++) {
        if (i > 0) putchar(',');
        print_json_str(mods[i]);
    }
    putchar(']');
}

static int post_ctrl_s_checked(HWND hwnd, char *err_out, int err_sz) {
    DWORD target_tid = GetWindowThreadProcessId(hwnd, NULL);
    DWORD my_tid = GetCurrentThreadId();
    if (!target_tid) {
        snprintf(err_out, err_sz, "target thread not found");
        return 0;
    }
    if (!AttachThreadInput(my_tid, target_tid, TRUE)) {
        snprintf(err_out, err_sz, "AttachThreadInput failed (%lu)", GetLastError());
        return 0;
    }

    BYTE ks[256];
    BYTE saved[256];
    int ok = 0;
    if (!GetKeyboardState(ks)) {
        snprintf(err_out, err_sz, "GetKeyboardState failed (%lu)", GetLastError());
        goto cleanup_detach;
    }
    memcpy(saved, ks, sizeof(ks));

    ks[VK_CONTROL] = 0x80;
    ks[VK_LCONTROL] = 0x80;
    if (!SetKeyboardState(ks)) {
        snprintf(err_out, err_sz, "SetKeyboardState failed (%lu)", GetLastError());
        goto cleanup_detach;
    }

    UINT sc = MapVirtualKeyW('S', MAPVK_VK_TO_VSC);
    LPARAM lparam_down = 1u | (sc << 16);
    LPARAM lparam_up = 1u | (sc << 16) | (1u << 30) | (1u << 31);
    BOOL p1 = PostMessageW(hwnd, WM_KEYDOWN, 'S', lparam_down);
    Sleep(45);
    BOOL p2 = PostMessageW(hwnd, WM_KEYUP, 'S', lparam_up);
    Sleep(80);

    SetKeyboardState(saved);
    if (!p1 || !p2) {
        snprintf(err_out, err_sz, "PostMessageW failed (%lu)", GetLastError());
    } else {
        ok = 1;
    }

cleanup_detach:
    AttachThreadInput(my_tid, target_tid, FALSE);
    return ok;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        printf("{\"ok\":false,\"outcome\":\"invalid_usage\",\"error\":\"usage: status | (save | save-force) [wait_ms] [expected_set]\"}\n");
        return 2;
    }

    EnumCtx ctx;
    ZeroMemory(&ctx, sizeof(ctx));
    EnumWindows(enum_main_cb, (LPARAM)&ctx);
    if (!ctx.main_hwnd) {
        printf("{\"ok\":false,\"outcome\":\"live_window_not_found\",\"error\":\"Ableton Live window not found in Wine prefix\"}\n");
        return 1;
    }
    if (ctx.main_count > 1) {
        printf("{\"ok\":false,\"outcome\":\"multiple_live_windows\",\"error\":\"Multiple visible Ableton Live windows found\"}\n");
        return 1;
    }

    collect_dialogs(&ctx);
    BOOL enabled = IsWindowEnabled(ctx.main_hwnd);
    HWND last_popup = GetLastActivePopup(ctx.main_hwnd);
    int popup_blocking = (last_popup != NULL && last_popup != ctx.main_hwnd && IsWindowVisible(last_popup));

    char title[1024] = {0};
    char set_name[512] = {0};
    int dirty = 0, is_untitled = 0;
    get_title_utf8(ctx.main_hwnd, title, sizeof(title));
    int title_recognized = parse_live_title(title, set_name, sizeof(set_name), &dirty, &is_untitled);

    const char *mods[8];
    int mod_count = collect_active_modifiers(mods, 8);

    const char *blocked = NULL;
    if (!title_recognized) blocked = "unrecognized_title";
    else if (is_untitled) blocked = "needs_save_as";
    else if (!enabled || popup_blocking || ctx.dialog_count > 0) blocked = "blocked_by_dialog";
    else if (mod_count > 0) blocked = "modifiers_active";

    if (strcmp(argv[1], "status") == 0) {
        printf("{\"ok\":true,\"hwnd\":\"0x%p\",\"live_pid\":%lu,\"title\":",
               (void *)ctx.main_hwnd, (unsigned long)ctx.live_pid);
        print_json_str(title);
        printf(",\"title_recognized\":%s,\"set_name\":", title_recognized ? "true" : "false");
        print_json_str(set_name);
        printf(",\"dirty\":%s,\"is_untitled\":%s,\"enabled\":%s,\"popup_blocking\":%s,\"modal_dialogs\":",
               dirty ? "true" : "false",
               is_untitled ? "true" : "false",
               enabled ? "true" : "false",
               popup_blocking ? "true" : "false");
        print_dialogs_json(&ctx);
        printf(",\"modifiers_held\":");
        print_modifiers_json(mods, mod_count);
        printf(",\"can_save\":%s,\"blocked_reason\":", blocked ? "false" : "true");
        if (blocked) print_json_str(blocked);
        else printf("null");
        printf("}\n");
        return 0;
    }

    int force = strcmp(argv[1], "save-force") == 0;
    if (force || strcmp(argv[1], "save") == 0) {
        int wait_ms = (argc >= 3) ? atoi(argv[2]) : 5000;
        if (wait_ms < 200) wait_ms = 200;
        if (wait_ms > 30000) wait_ms = 30000;
        const char *expected_set = (argc >= 4 && argv[3][0] != '\0') ? argv[3] : NULL;

        if (blocked) {
            printf("{\"ok\":false,\"outcome\":");
            print_json_str(blocked);
            printf(",\"dispatched\":false,\"set_name\":");
            print_json_str(set_name);
            printf(",\"title_before\":");
            print_json_str(title);
            printf(",\"modal_dialogs\":");
            print_dialogs_json(&ctx);
            printf(",\"modifiers_held\":");
            print_modifiers_json(mods, mod_count);
            printf("}\n");
            return 1;
        }
        if (expected_set && strcmp(set_name, expected_set) != 0) {
            printf("{\"ok\":false,\"outcome\":\"wrong_set\",\"dispatched\":false,\"expected_set\":");
            print_json_str(expected_set);
            printf(",\"set_name\":");
            print_json_str(set_name);
            printf(",\"title_before\":");
            print_json_str(title);
            printf("}\n");
            return 1;
        }
        if (!dirty && !force) {
            printf("{\"ok\":true,\"outcome\":\"already_clean\",\"dispatched\":false,\"dirty_before\":false,\"dirty_after\":false,\"set_name\":");
            print_json_str(set_name);
            printf(",\"title_before\":");
            print_json_str(title);
            printf(",\"title_after\":");
            print_json_str(title);
            printf("}\n");
            return 0;
        }

        char err[256] = {0};
        if (!post_ctrl_s_checked(ctx.main_hwnd, err, sizeof(err))) {
            printf("{\"ok\":false,\"outcome\":\"dispatch_failed\",\"dispatched\":false,\"error\":");
            print_json_str(err);
            printf("}\n");
            return 1;
        }

        char after[1024] = {0};
        char set_after[512] = {0};
        int dirty_after = 1, untitled_after = 0, rec_after = 0;
        const char *outcome = "timeout_outcome_unknown";
        int ok = 0;
        int elapsed = 0;

        while (elapsed < wait_ms) {
            if (!IsWindow(ctx.main_hwnd)) {
                outcome = "window_lost";
                break;
            }
            collect_dialogs(&ctx);
            HWND p = GetLastActivePopup(ctx.main_hwnd);
            if (!IsWindowEnabled(ctx.main_hwnd) || ctx.dialog_count > 0 || (p != NULL && p != ctx.main_hwnd && IsWindowVisible(p))) {
                outcome = "blocked_by_dialog";
                break;
            }
            get_title_utf8(ctx.main_hwnd, after, sizeof(after));
            rec_after = parse_live_title(after, set_after, sizeof(set_after), &dirty_after, &untitled_after);
            if (rec_after && strcmp(set_after, set_name) == 0 && !dirty_after) {
                outcome = dirty ? "saved_title_cleared" : "dispatched_unverified";
                ok = 1;
                break;
            }
            Sleep(100);
            elapsed += 100;
        }

        printf("{\"ok\":%s,\"outcome\":", ok ? "true" : "false");
        print_json_str(outcome);
        printf(",\"dispatched\":true,\"dirty_before\":%s,\"dirty_after\":%s,\"set_name\":",
               dirty ? "true" : "false", dirty_after ? "true" : "false");
        print_json_str(set_name);
        printf(",\"title_before\":");
        print_json_str(title);
        printf(",\"title_after\":");
        print_json_str(after);
        printf(",\"modal_dialogs\":");
        print_dialogs_json(&ctx);
        printf("}\n");
        return ok ? 0 : 1;
    }

    printf("{\"ok\":false,\"outcome\":\"unknown_command\",\"error\":\"unknown command\"}\n");
    return 2;
}
