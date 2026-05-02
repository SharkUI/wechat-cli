/*
 * find_img_key_macos.c - read-only macOS WeChat image key scanner
 *
 * Scans WeChat process memory for the 16-byte AES key used by WeChat 4.x
 * image .dat files. It validates candidates against a local V2/V4 .dat sample.
 *
 * Safety boundary:
 *   - read-only process memory scanning
 *   - no injection, no hooks, no codesign, no writes to WeChat files
 *
 * Build:
 *   cc -O2 -o find_img_key_macos.arm64 find_img_key_macos.c -framework Foundation
 *
 * Usage:
 *   sudo ./find_img_key_macos.arm64 /path/to/sample.dat [pid]
 */

#include <CommonCrypto/CommonCryptor.h>
#include <mach/mach.h>
#include <mach/mach_vm.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define CHUNK_SIZE (2 * 1024 * 1024)
#define OVERLAP 128

static const unsigned char ZERO16[16] = {0};

static pid_t find_wechat_pid(void) {
    FILE *fp = popen("pgrep -x WeChat", "r");
    if (!fp) return -1;
    char buf[64];
    pid_t pid = -1;
    if (fgets(buf, sizeof(buf), fp)) pid = atoi(buf);
    pclose(fp);
    return pid;
}

static unsigned int le32(const unsigned char *buf) {
    return ((unsigned int)buf[0]) |
           ((unsigned int)buf[1] << 8) |
           ((unsigned int)buf[2] << 16) |
           ((unsigned int)buf[3] << 24);
}

static int read_sample_block(const char *path, unsigned char out[32]) {
    FILE *f = fopen(path, "rb");
    if (!f) {
        fprintf(stderr, "Cannot open sample: %s\n", path);
        return -1;
    }
    unsigned char header[15];
    if (fread(header, 1, 15, f) != 15) {
        fclose(f);
        fprintf(stderr, "Sample too short\n");
        return -1;
    }
    if (!((header[0] == 0x07 && header[1] == 0x08 && header[2] == 0x56 &&
           (header[3] == 0x31 || header[3] == 0x32)))) {
        fclose(f);
        fprintf(stderr, "Sample is not WeChat 4.x image .dat (expected 07085631/07085632)\n");
        return -1;
    }
    if (fread(out, 1, 32, f) != 32) {
        fclose(f);
        fprintf(stderr, "Sample has no encrypted first blocks\n");
        return -1;
    }
    fclose(f);
    return 0;
}

static void to_hex(const unsigned char *buf, size_t len, char *out) {
    static const char *hex = "0123456789abcdef";
    for (size_t i = 0; i < len; i++) {
        out[i * 2] = hex[buf[i] >> 4];
        out[i * 2 + 1] = hex[buf[i] & 0x0F];
    }
    out[len * 2] = '\0';
}

static int valid_jpeg_start(const unsigned char *buf) {
    if (!(buf[0] == 0xFF && buf[1] == 0xD8 && buf[2] == 0xFF)) return 0;
    unsigned char marker = buf[3];
    if (marker < 0xC0 || marker > 0xFE) return 0;
    if (marker == 0xD8 || marker == 0xD9 || (marker >= 0xD0 && marker <= 0xD7)) return 0;
    return 1;
}

static int valid_bmp_start(const unsigned char *buf) {
    if (!(buf[0] == 0x42 && buf[1] == 0x4D)) return 0;
    unsigned int file_size = le32(buf + 2);
    unsigned int pixel_offset = le32(buf + 10);
    unsigned int dib_size = le32(buf + 14);
    if (file_size < 54 || file_size > 200 * 1024 * 1024) return 0;
    if (pixel_offset < 54 || pixel_offset >= file_size) return 0;
    if (!(dib_size == 12 || dib_size == 40 || dib_size == 52 || dib_size == 56 || dib_size == 108 || dib_size == 124)) return 0;
    if (buf[6] != 0 || buf[7] != 0 || buf[8] != 0 || buf[9] != 0) return 0;
    return 1;
}

static int known_image_header(const unsigned char *buf) {
    if (valid_jpeg_start(buf)) return 1; /* jpg */
    if (buf[0] == 0x89 && buf[1] == 0x50 && buf[2] == 0x4E && buf[3] == 0x47) return 1; /* png */
    if (buf[0] == 0x47 && buf[1] == 0x49 && buf[2] == 0x46 && buf[3] == 0x38) return 1; /* gif */
    if (buf[0] == 0x49 && buf[1] == 0x49 && buf[2] == 0x2A && buf[3] == 0x00) return 1; /* tiff */
    if (valid_bmp_start(buf)) return 1; /* bmp */
    if (buf[0] == 0x77 && buf[1] == 0x78 && buf[2] == 0x67 && buf[3] == 0x66) return 1; /* wxgf */
    if (buf[4] == 0x66 && buf[5] == 0x74 && buf[6] == 0x79 && buf[7] == 0x70) return 1; /* heic/heif */
    return 0;
}

static int plausible_ascii_key(const unsigned char *buf) {
    int letters_or_digits = 0;
    for (int i = 0; i < 16; i++) {
        unsigned char c = buf[i];
        if (!((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '_' || c == '-' || c == '.')) {
            return 0;
        }
        if ((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')) {
            letters_or_digits++;
        }
    }
    return letters_or_digits >= 12;
}

static int validate_key(const unsigned char key[16], const unsigned char sample_block[32]) {
    unsigned char decrypted[32];
    size_t moved = 0;
    CCCryptorStatus status = CCCrypt(
        kCCDecrypt,
        kCCAlgorithmAES,
        kCCOptionECBMode,
        key,
        kCCKeySizeAES128,
        NULL,
        sample_block,
        32,
        decrypted,
        32,
        &moved
    );
    if (status != kCCSuccess || moved != 32) return 0;
    return known_image_header(decrypted);
}

static int search_ascii_memory(const unsigned char *buf, size_t len, const unsigned char sample_block[32], char key_hex[33]) {
    if (len < 16) return 0;
    for (size_t pos = 0; pos + 16 <= len; pos++) {
        const unsigned char *candidate = buf + pos;
        if (!plausible_ascii_key(candidate)) continue;
        if (validate_key(candidate, sample_block)) {
            to_hex(candidate, 16, key_hex);
            return 1;
        }
    }
    return 0;
}

static int search_memory(const unsigned char *buf, size_t len, const unsigned char sample_block[32], char key_hex[33], int deep) {
    if (len < 64) return 0;
    size_t pos = 0;
    while (pos + 16 <= len) {
        while (pos < len && buf[pos] != 0x00) pos++;
        if (pos >= len) break;

        size_t zero_start = pos;
        while (pos < len && buf[pos] == 0x00) pos++;
        size_t zero_len = pos - zero_start;
        if (zero_len < 16) continue;

        ssize_t align = (ssize_t)zero_start;

        ssize_t min_offset = deep ? -2048 : -512;
        ssize_t max_offset = deep ? 512 : 128;
        for (ssize_t offset = min_offset; offset <= max_offset; offset += 16) {
            ssize_t key_off = align + offset;
            if (key_off < 0 || key_off + 16 > (ssize_t)len) continue;
            const unsigned char *candidate = buf + key_off;
            if (memcmp(candidate, ZERO16, 16) == 0) continue;
            if (validate_key(candidate, sample_block)) {
                to_hex(candidate, 16, key_hex);
                return 1;
            }
        }
    }
    return 0;
}

int main(int argc, char *argv[]) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s /path/to/sample.dat [pid]\n", argv[0]);
        return 2;
    }

    unsigned char sample_block[32];
    if (read_sample_block(argv[1], sample_block) != 0) return 2;

    int deep = 0;
    pid_t pid = -1;
    for (int i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--deep") == 0) {
            deep = 1;
        } else {
            pid = atoi(argv[i]);
        }
    }
    if (pid <= 0) pid = find_wechat_pid();
    if (pid <= 0) {
        fprintf(stderr, "WeChat not running or invalid PID\n");
        return 1;
    }

    printf("WeChat PID: %d\n", pid);
    printf("Read-only image key scan started%s\n", deep ? " (deep)" : "");
    fflush(stdout);

    task_t task;
    kern_return_t kr = task_for_pid(mach_task_self(), pid, &task);
    if (kr != KERN_SUCCESS) {
        fprintf(stderr, "task_for_pid failed: %d\n", kr);
        fflush(stderr);
        return 1;
    }

    mach_vm_address_t addr = 0;
    size_t total_scanned = 0;
    int region_count = 0;
    char key_hex[33];

    while (1) {
        mach_vm_size_t size = 0;
        vm_region_basic_info_data_64_t info;
        mach_msg_type_number_t info_count = VM_REGION_BASIC_INFO_COUNT_64;
        mach_port_t obj_name;

        kr = mach_vm_region(task, &addr, &size, VM_REGION_BASIC_INFO_64,
                            (vm_region_info_t)&info, &info_count, &obj_name);
        if (kr != KERN_SUCCESS) break;
        if (size == 0) {
            addr++;
            continue;
        }

        if ((info.protection & (VM_PROT_READ | VM_PROT_WRITE)) == (VM_PROT_READ | VM_PROT_WRITE)) {
            region_count++;
            mach_vm_address_t ca = addr;
            while (ca < addr + size) {
                mach_vm_size_t cs = addr + size - ca;
                if (cs > CHUNK_SIZE) cs = CHUNK_SIZE;

                vm_offset_t data;
                mach_msg_type_number_t dc;
                kr = mach_vm_read(task, ca, cs, &data, &dc);
                if (kr == KERN_SUCCESS) {
                    total_scanned += dc;
                    if (search_memory((const unsigned char *)data, dc, sample_block, key_hex, deep) ||
                        (deep && search_ascii_memory((const unsigned char *)data, dc, sample_block, key_hex))) {
                        printf("IMAGE_V4_AES_KEY=%s\n", key_hex);
                        mach_vm_deallocate(mach_task_self(), data, dc);
                        return 0;
                    }
                    mach_vm_deallocate(mach_task_self(), data, dc);
                }

                if (cs > OVERLAP) ca += cs - OVERLAP;
                else ca += cs;
            }
        }
        addr += size;
    }

    printf("Scan complete: %zuMB scanned, %d regions\n", total_scanned / 1024 / 1024, region_count);
    fprintf(stderr, "No valid image key found\n");
    fflush(stdout);
    fflush(stderr);
    return 1;
}
