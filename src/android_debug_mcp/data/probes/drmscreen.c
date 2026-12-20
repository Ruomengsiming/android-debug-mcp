/*
 * drmscreen.c - DRM/KMS scanout frame readback probe for Android recovery
 *
 * Purpose: determine whether a device-side static probe can read back the
 * recovery's current screen content (msm_drm/DPU, /dev/dri/card0).
 *
 * DRM has NO dedicated "read back the scanout frame" API. The only standard
 * path is:
 *   1) GETRESOURCES / GETPLANERESOURCES / GETPLANE -> find active plane fb_id
 *   2) GETFB2(fb_id)    -> width/height/pixel_format/pitches/offsets + GEM handle
 *   3) PRIME_HANDLE_TO_FD(handle) -> dma-buf fd
 *   4) mmap(fd)         -> pixel bytes
 * Every step may be refused by the driver (errno). We report each errno
 * truthfully; we never fake success with a black/blank frame. The caller
 * decides UNSUPPORTED from this output.
 *
 * All structs replicate include/uapi/drm/drm.h and drm_mode.h field-by-field.
 * ioctl number = _IOWR('d', nr, struct), which encodes sizeof(struct), so the
 * layout must be byte-exact under arm64 natural alignment.
 *
 * Compile (NDK r29 generic clang, static arm64):
 *   clang --target=aarch64-linux-android21 -static -O1 -o drmscreen drmscreen.c
 */

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

/* Linux UAPI field types. On arm64, kernel __u64 is 'unsigned long long'
 * while uint64_t is 'unsigned long'; they are distinct types. Use the
 * explicit kernel-width types to avoid clashing with the sysroot's
 * asm-generic/int-ll64.h typedefs. */
typedef unsigned short      k16;   /* __u16 */
typedef unsigned int        k32;   /* __u32 */
typedef unsigned long long  k64;   /* __u64 */
typedef int                 ks32;  /* __s32 */

/* ioctl encoding: reuse the sysroot's asm-generic/ioctl.h _IO/_IOR/_IOW/_IOWR
 * (identical to kernel on arm64; dir in the top 2 bits; request is unsigned
 * int). Wrap into unsigned int to avoid implicit-conversion warnings. */
#define DRM_IOCTL_BASE 'd'
#define DRM_IO(nr)         ((unsigned int)_IO(DRM_IOCTL_BASE, (nr)))
#define DRM_IOR(nr, type)  ((unsigned int)_IOR(DRM_IOCTL_BASE, (nr), type))
#define DRM_IOW(nr, type)  ((unsigned int)_IOW(DRM_IOCTL_BASE, (nr), type))
#define DRM_IOWR(nr, type) ((unsigned int)_IOWR(DRM_IOCTL_BASE, (nr), type))

/* ---- include/uapi/drm/drm.h ---- */
struct drm_version {
  int version_major, version_minor, version_patchlevel;
  size_t name_len;
  char *name;
  size_t date_len;
  char *date;
  size_t desc_len;
  char *desc;
};
struct drm_get_cap { k64 capability; k64 value; };
struct drm_set_client_cap { k64 capability; k64 value; };
struct drm_prime_handle { k32 handle; k32 flags; ks32 fd; };
struct drm_mode_create_dumb {
  k32 height;
  k32 width;
  k32 bpp;
  k32 flags;
  k32 handle;
  k32 pitch;
  k64 size;
};
struct drm_mode_map_dumb { k32 handle; k32 pad; k64 offset; };
struct drm_mode_destroy_dumb { k32 handle; };

/* ---- include/uapi/drm/drm_mode.h ---- */
#define DRM_DISPLAY_MODE_LEN 32
struct drm_mode_modeinfo {
  k32 clock;
  k16 hdisplay, hsync_start, hsync_end, htotal, hskew;
  k16 vdisplay, vsync_start, vsync_end, vtotal, vscan;
  k32 vrefresh;
  k32 flags;
  k32 type;
  char name[DRM_DISPLAY_MODE_LEN];
};
struct drm_mode_card_res {
  k64 fb_id_ptr, crtc_id_ptr, connector_id_ptr, encoder_id_ptr;
  k32 count_fbs, count_crtcs, count_connectors, count_encoders;
  k32 min_width, max_width, min_height, max_height;
};
struct drm_mode_crtc {
  k64 set_connectors_ptr;
  k32 count_connectors;
  k32 crtc_id;
  k32 fb_id;
  k32 x, y;
  k32 gamma_size;
  k32 mode_valid;
  struct drm_mode_modeinfo mode;
};
struct drm_mode_get_connector {
  k64 encoders_ptr;
  k64 modes_ptr;
  k64 props_ptr;
  k64 prop_values_ptr;
  k32 count_modes;
  k32 count_props;
  k32 count_encoders;
  k32 encoder_id;
  k32 connector_id;
  k32 connector_type;
  k32 connector_type_id;
  k32 connection;
  k32 mm_width, mm_height;
  k32 subpixel;
  k32 pad;
};
struct drm_mode_get_plane_res { k64 plane_id_ptr; k32 count_planes; };
struct drm_mode_get_plane {
  k32 plane_id;
  k32 crtc_id;
  k32 fb_id;
  k32 possible_crtcs;
  k32 gamma_size;
  k32 count_format_types;
  k64 format_type_ptr;
};
struct drm_mode_fb_cmd2 {
  k32 fb_id;
  k32 width, height, pixel_format, flags;
  k32 handles[4];
  k32 pitches[4];
  k32 offsets[4];
  k64 modifier[4];
};
struct drm_mode_fb_cmd {
  k32 fb_id;
  k32 width, height, pitch, bpp, depth;
  k32 handle;
};

/* ---- ioctl numbers (fixed nr values from drm.h) ---- */
#define DRM_IOCTL_VERSION               DRM_IOWR(0x00, struct drm_version)
#define DRM_IOCTL_GET_CAP               DRM_IOWR(0x0c, struct drm_get_cap)
#define DRM_IOCTL_SET_CLIENT_CAP        DRM_IOW(0x0d, struct drm_set_client_cap)
#define DRM_IOCTL_PRIME_HANDLE_TO_FD    DRM_IOWR(0x2d, struct drm_prime_handle)
#define DRM_IOCTL_MODE_GETRESOURCES     DRM_IOWR(0xA0, struct drm_mode_card_res)
#define DRM_IOCTL_MODE_GETCRTC         DRM_IOWR(0xA1, struct drm_mode_crtc)
#define DRM_IOCTL_MODE_GETCONNECTOR     DRM_IOWR(0xA7, struct drm_mode_get_connector)
#define DRM_IOCTL_MODE_CREATE_DUMB      DRM_IOWR(0xB2, struct drm_mode_create_dumb)
#define DRM_IOCTL_MODE_MAP_DUMB         DRM_IOWR(0xB3, struct drm_mode_map_dumb)
#define DRM_IOCTL_MODE_DESTROY_DUMB     DRM_IOWR(0xB4, struct drm_mode_destroy_dumb)
#define DRM_IOCTL_MODE_GETPLANERESOURCES DRM_IOWR(0xB5, struct drm_mode_get_plane_res)
#define DRM_IOCTL_MODE_GETPLANE          DRM_IOWR(0xB6, struct drm_mode_get_plane)
#define DRM_IOCTL_MODE_GETFB             DRM_IOWR(0xAD, struct drm_mode_fb_cmd)
#define DRM_IOCTL_MODE_GETFB2            DRM_IOWR(0xCE, struct drm_mode_fb_cmd2)

#define DRM_CAP_DUMB_BUFFER 0x1
#define DRM_CAP_PRIME       0x5
#define DRM_CLIENT_CAP_UNIVERSAL_PLANES 2

#define DRM_FORMAT_XRGB8888 0x34325258u
#define DRM_FORMAT_ARGB8888 0x34325241u
#define DRM_FORMAT_RGBX8888 0x34325852u
#define DRM_FORMAT_BGRA8888 0x41424742u

static const char *fmt_str(k32 f, char *buf, size_t n) {
  static const unsigned v[4] = { DRM_FORMAT_XRGB8888, DRM_FORMAT_ARGB8888,
                                 DRM_FORMAT_RGBX8888, DRM_FORMAT_BGRA8888 };
  static const char *s[4] = { "XRGB8888", "ARGB8888", "RGBX8888", "BGRA8888" };
  unsigned k;
  for (k = 0; k < 4; k++)
    if (f == v[k]) { snprintf(buf, n, "%s", s[k]); return buf; }
  snprintf(buf, n, "0x%08x ('%c%c%c%c')", f,
           (int)(f & 0xff), (int)((f >> 8) & 0xff),
           (int)((f >> 16) & 0xff), (int)((f >> 24) & 0xff));
  return buf;
}

static void hexdump(const unsigned char *p, size_t n, size_t cap) {
  size_t i, m = n < cap ? n : cap;
  printf("    hex[0..%zu]: ", m);
  for (i = 0; i < m; i++) printf("%02x", p[i]);
  printf("\n");
}

/* Sample statistics: distinguish a real frame from an all-zero / constant
 * blank buffer. We never claim success based on this alone; the caller must
 * also require the ioctl path to have succeeded end-to-end. */
static void stats(const unsigned char *p, size_t n) {
  static int hist[256];
  size_t i, stride, z = 0, one = 0;
  int distinct = 0, lo = 255, hi = -1;
  memset(hist, 0, sizeof(hist));
  stride = n / (n < 1048576 ? n : 1048576);
  if (!stride) stride = 1;
  for (i = 0; i < n; i += stride) {
    unsigned c = p[i];
    if (!hist[c]) distinct++;
    hist[c]++;
    if (c == 0) z++;
    if (c == 0xff) one++;
    if ((int)c < lo) lo = c;
    if ((int)c > hi) hi = c;
  }
  printf("    stats: samples=%zu distinct_bytes=%d min=%d max=%d "
         "zero_frac=%.3f off_frac=%.3f\n",
         i, distinct, lo, hi, (double)z / (double)(i ? i : 1),
         (double)one / (double)(i ? i : 1));
}

static void try_readback(int fd, k32 fb_id, const char *tag, int do_dump,
                         const char *outfile) {
  struct drm_mode_fb_cmd2 fb;
  struct drm_prime_handle ph;
  k64 want = 0, fsize = 0;
  void *map = MAP_FAILED;
  int pfd = -1;
  char fstr[64];
  memset(&fb, 0, sizeof(fb));
  fb.fb_id = fb_id;
  if (ioctl(fd, DRM_IOCTL_MODE_GETFB2, &fb) != 0) {
    printf("  [%s] GETFB2(fb=%u) FAIL errno=%d (%s)\n", tag, fb_id, errno,
           strerror(errno));
    return;
  }
  printf("  [%s] GETFB2(fb=%u) OK: w=%u h=%u fmt=%s flags=0x%x "
         "h0=%u pitch0=%u off0=%u mod0=0x%llx\n", tag, fb_id, fb.width,
         fb.height, fmt_str(fb.pixel_format, fstr, sizeof(fstr)), fb.flags,
         fb.handles[0], fb.pitches[0], fb.offsets[0],
         (unsigned long long)fb.modifier[0]);
  if (!fb.handles[0]) {
    printf("  [%s] handles[0]=0: no GEM handle returned (needs DRM master or "
           "CAP_SYS_ADMIN). Abort.\n", tag);
    return;
  }
  memset(&ph, 0, sizeof(ph));
  ph.handle = fb.handles[0];
  if (ioctl(fd, DRM_IOCTL_PRIME_HANDLE_TO_FD, &ph) != 0) {
    printf("  [%s] PRIME_HANDLE_TO_FD FAIL errno=%d (%s) [handle=%u]\n", tag,
           errno, strerror(errno), ph.handle);
    return;
  }
  pfd = ph.fd;
  printf("  [%s] PRIME fd=%d\n", tag, pfd);
  {
    struct stat st;
    if (fstat(pfd, &st) == 0) fsize = (k64)st.st_size;
  }
  want = (k64)fb.offsets[0] + (k64)fb.pitches[0] * fb.height;
  if (fsize && fsize < want) want = fsize;
  map = mmap(NULL, want, PROT_READ, MAP_SHARED, pfd, 0);
  if (map == MAP_FAILED) {
    printf("  [%s] mmap(PRIME fd) FAIL errno=%d (%s) size=%llu [fsize=%llu]\n",
           tag, errno, strerror(errno), (unsigned long long)want,
           (unsigned long long)fsize);
  } else {
    printf("  [%s] mmap OK size=%llu map=%p\n", tag, (unsigned long long)want,
           map);
    hexdump((unsigned char *)map, want, 256);
    stats((unsigned char *)map, want);
    if (do_dump && outfile) {
      int od = open(outfile, O_WRONLY | O_CREAT | O_TRUNC, 0644);
      if (od < 0) printf("  [%s] open(%s) FAIL errno=%d (%s)\n", tag, outfile,
                         errno, strerror(errno));
      else {
        size_t w = 0;
        while (w < want) {
          ssize_t c = write(od, (unsigned char *)map + w, want - w);
          if (c <= 0) break;
          w += (size_t)c;
        }
        close(od);
        printf("  [%s] wrote %llu of %llu bytes to %s\n", tag,
               (unsigned long long)w, (unsigned long long)want, outfile);
      }
    }
  }
  if (pfd >= 0) close(pfd);
  if (map != MAP_FAILED) munmap(map, want);
}

int main(int argc, char **argv) {
  const char *outfile = NULL;
  int dumbtest = 0;
  int fd = -1;
  size_t t;

  for (t = 1; t < (size_t)argc; t++) {
    if (!strcmp(argv[t], "--dumbtest")) dumbtest = 1;
    else if (!outfile) outfile = argv[t];
  }
  printf("drmscreen: DRM/KMS scanout readback probe\n");
  printf("args: outfile=%s dumbtest=%d euid=%u\n",
         outfile ? outfile : "(none)", dumbtest, (unsigned)getuid());

  printf("[layout] sizeof fb_cmd2=%zu card_res=%zu crtc=%zu get_plane=%zu "
         "plane_res=%zu connector=%zu modeinfo=%zu prime=%zu dumb=%zu\n",
         sizeof(struct drm_mode_fb_cmd2), sizeof(struct drm_mode_card_res),
         sizeof(struct drm_mode_crtc), sizeof(struct drm_mode_get_plane),
         sizeof(struct drm_mode_get_plane_res),
         sizeof(struct drm_mode_get_connector),
         sizeof(struct drm_mode_modeinfo), sizeof(struct drm_prime_handle),
         sizeof(struct drm_mode_create_dumb));

  fd = open("/dev/dri/card0", O_RDWR);
  if (fd < 0) {
    printf("[open /dev/dri/card0] FAIL errno=%d (%s)\n", errno, strerror(errno));
    printf("VERDICT: READBACK_FAILED step=open errno=%d\n", errno);
    return 2;
  }
  printf("[open /dev/dri/card0] OK fd=%d\n", fd);

  {
    struct drm_version ver;
    char nm[128], dt[128];
    memset(&ver, 0, sizeof(ver));
    ver.name_len = sizeof(nm) - 1; ver.name = nm;
    ver.date_len = sizeof(dt) - 1; ver.date = dt;
    if (ioctl(fd, DRM_IOCTL_VERSION, &ver) == 0)
      printf("[getversion] OK v%d.%d.%d name='%s' date='%s'\n",
             ver.version_major, ver.version_minor, ver.version_patchlevel,
             nm, dt);
    else printf("[getversion] FAIL errno=%d (%s)\n", errno, strerror(errno));
  }
  {
    struct drm_get_cap cap;
    cap.capability = DRM_CAP_PRIME; cap.value = 0;
    if (ioctl(fd, DRM_IOCTL_GET_CAP, &cap) == 0)
      printf("[getcap] PRIME=0x%llx\n", (unsigned long long)cap.value);
    else printf("[getcap] PRIME FAIL errno=%d (%s)\n", errno, strerror(errno));
    cap.capability = DRM_CAP_DUMB_BUFFER; cap.value = 0;
    if (ioctl(fd, DRM_IOCTL_GET_CAP, &cap) == 0)
      printf("[getcap] DUMB=0x%llx\n", (unsigned long long)cap.value);
    else printf("[getcap] DUMB FAIL errno=%d (%s)\n", errno, strerror(errno));
  }
  {
    struct drm_set_client_cap cc;
    cc.capability = DRM_CLIENT_CAP_UNIVERSAL_PLANES; cc.value = 1;
    if (ioctl(fd, DRM_IOCTL_SET_CLIENT_CAP, &cc) == 0)
      printf("[setcap] UNIVERSAL_PLANES OK\n");
    else printf("[setcap] UNIVERSAL_PLANES FAIL errno=%d (%s)\n",
               errno, strerror(errno));
  }

  /* One GETRESOURCES for counts, then one with all id pointers set. */
  {
    struct drm_mode_card_res res;
    k32 fbs[128], crtcs[64], conns[64];
    unsigned i, nf, nc, nco;
    memset(&res, 0, sizeof(res));
    if (ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) != 0) {
      printf("[getresources] FAIL errno=%d (%s)\n", errno, strerror(errno));
    } else {
      printf("[getresources] counts: fbs=%u crtcs=%u conns=%u encoders=%u "
             "range=%ux%u..%ux%u\n", res.count_fbs, res.count_crtcs,
             res.count_connectors, res.count_encoders, res.min_width,
             res.min_height, res.max_width, res.max_height);
      nf = res.count_fbs < 128 ? res.count_fbs : 128;
      nc = res.count_crtcs < 64 ? res.count_crtcs : 64;
      nco = res.count_connectors < 64 ? res.count_connectors : 64;
      res.fb_id_ptr = (k64)(uintptr_t)fbs;
      res.crtc_id_ptr = (k64)(uintptr_t)crtcs;
      res.connector_id_ptr = (k64)(uintptr_t)conns;
      res.count_fbs = nf;
      res.count_crtcs = nc;
      res.count_connectors = nco;
      if (ioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) != 0) {
        printf("[getresources] ids FAIL errno=%d (%s)\n", errno,
               strerror(errno));
      } else {
        printf("[getresources] fb_ids[0..%u]:", res.count_fbs);
        for (i = 0; i < res.count_fbs; i++) printf(" %u", fbs[i]);
        printf("\n");
        printf("[getresources] crtc_ids[0..%u]:", res.count_crtcs);
        for (i = 0; i < res.count_crtcs; i++) printf(" %u", crtcs[i]);
        printf("\n");
        printf("[getresources] connector_ids[0..%u]:", res.count_connectors);
        for (i = 0; i < res.count_connectors; i++) printf(" %u", conns[i]);
        printf("\n");
      }

      /* GETCRTC for each crtc: reveal the active fb and mode */
      for (i = 0; i < nc; i++) {
        struct drm_mode_crtc cr;
        memset(&cr, 0, sizeof(cr));
        cr.crtc_id = crtcs[i];
        if (ioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cr) != 0) {
          printf("  crtc id=%u GETCRTC FAIL errno=%d (%s)\n", crtcs[i], errno,
                 strerror(errno));
          continue;
        }
        printf("  crtc id=%u fb_id=%u mode_valid=%u x=%u y=%u gamma=%u "
               "mode=%ux%u@%u flags=0x%x\n", cr.crtc_id, cr.fb_id,
               cr.mode_valid, cr.x, cr.y, cr.gamma_size, cr.mode.hdisplay,
               cr.mode.vdisplay, cr.mode.vrefresh, cr.mode.flags);
      }
      /* GETCONNECTOR for each connector: connection + modes + encoder */
      for (i = 0; i < nco; i++) {
        struct drm_mode_get_connector cn;
        k32 emodes[8];
        memset(&cn, 0, sizeof(cn));
        cn.connector_id = conns[i];
        cn.count_modes = 1;               /* first pass: just count modes */
        cn.modes_ptr = (k64)(uintptr_t)emodes;
        cn.count_encoders = 0;
        cn.encoders_ptr = 0;
        if (ioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, &cn) != 0) {
          printf("  connector id=%u GETCONNECTOR FAIL errno=%d (%s)\n",
                 conns[i], errno, strerror(errno));
          continue;
        }
        printf("  connector id=%u type=%u/%u conn=%u encoder=%u modes=%u "
               "mm=%ux%u subpixel=%u\n", cn.connector_id, cn.connector_type,
               cn.connector_type_id, cn.connection, cn.encoder_id,
               cn.count_modes, cn.mm_width, cn.mm_height, cn.subpixel);
      }
    }
  }

  /* Enumerate planes, collect active fb_ids, then readback each. */
  {
    struct drm_mode_get_plane_res pr;
    k32 pids[64];
    k32 fbs[64];
    unsigned n = 0, i, j;
    memset(&pr, 0, sizeof(pr));
    if (ioctl(fd, DRM_IOCTL_MODE_GETPLANERESOURCES, &pr) != 0) {
      printf("[getplaneres] FAIL errno=%d (%s)\n", errno, strerror(errno));
    } else {
      n = pr.count_planes;
      if (n > 64) n = 64;
      pr.plane_id_ptr = (k64)(uintptr_t)pids;
      pr.count_planes = n;
      if (ioctl(fd, DRM_IOCTL_MODE_GETPLANERESOURCES, &pr) != 0) {
        printf("[getplaneres] ids FAIL errno=%d (%s)\n", errno,
               strerror(errno));
      } else {
        printf("[getplaneres] OK count_planes=%u\n", pr.count_planes);
        for (i = 0; i < n; i++) {
          struct drm_mode_get_plane gp;
          memset(&gp, 0, sizeof(gp));
          gp.plane_id = pids[i];
          if (ioctl(fd, DRM_IOCTL_MODE_GETPLANE, &gp) != 0) {
            printf("  plane[%u] id=%u GETPLANE FAIL errno=%d (%s)\n", i,
                   pids[i], errno, strerror(errno));
            continue;
          }
          printf("  plane[%u] id=%u crtc_id=%u fb_id=%u possible=0x%x "
                 "formats=%u\n", i, gp.plane_id, gp.crtc_id, gp.fb_id,
                 gp.possible_crtcs, gp.count_format_types);
          if (gp.fb_id) {
            for (j = 0; j < n; j++) if (fbs[j] == gp.fb_id) break;
            if (j == n && n < 64) fbs[n++] = gp.fb_id;
          }
        }
      }
    }
    printf("[planes] active fb dedup count=%u\n", n);
    for (j = 0; j < n; j++) {
      char tag[32];
      snprintf(tag, sizeof(tag), "fb2#%u", fbs[j]);
      try_readback(fd, fbs[j], tag, 1, outfile);
      /* legacy GETFB path as well, for completeness; if it yields a GEM
       * handle, attempt PRIME export + mmap readback on that handle. */
      {
        struct drm_mode_fb_cmd lf;
        memset(&lf, 0, sizeof(lf));
        lf.fb_id = fbs[j];
        if (ioctl(fd, DRM_IOCTL_MODE_GETFB, &lf) != 0)
          printf("  [legacy GETFB fb=%u] FAIL errno=%d (%s)\n", fbs[j], errno,
                 strerror(errno));
        else {
          printf("  [legacy GETFB fb=%u] OK: w=%u h=%u pitch=%u bpp=%u "
                 "depth=%u handle=%u\n", lf.fb_id, lf.width, lf.height,
                 lf.pitch, lf.bpp, lf.depth, lf.handle);
          if (lf.handle) {
            struct drm_prime_handle ph;
            k64 want = (k64)lf.pitch * lf.height;
            k64 fsize = 0;
            void *map = MAP_FAILED;
            int pfd = -1;
            memset(&ph, 0, sizeof(ph));
            ph.handle = lf.handle;
            if (ioctl(fd, DRM_IOCTL_PRIME_HANDLE_TO_FD, &ph) != 0) {
              printf("  [legacy->PRIME fb=%u] PRIME_HANDLE_TO_FD FAIL "
                     "errno=%d (%s) [handle=%u]\n", lf.fb_id, errno,
                     strerror(errno), lf.handle);
            } else {
              pfd = ph.fd;
              printf("  [legacy->PRIME fb=%u] fd=%d\n", lf.fb_id, pfd);
              {
                struct stat st;
                if (fstat(pfd, &st) == 0) fsize = (k64)st.st_size;
              }
              if (fsize && fsize < want) want = fsize;
              map = mmap(NULL, want, PROT_READ, MAP_SHARED, pfd, 0);
              if (map == MAP_FAILED)
                printf("  [legacy->PRIME fb=%u] mmap FAIL errno=%d (%s) "
                       "size=%llu [fsize=%llu]\n", lf.fb_id, errno,
                       strerror(errno), (unsigned long long)want,
                       (unsigned long long)fsize);
              else {
                printf("  [legacy->PRIME fb=%u] mmap OK size=%llu map=%p\n",
                       lf.fb_id, (unsigned long long)want, map);
                hexdump((unsigned char *)map, want, 256);
                stats((unsigned char *)map, want);
                if (outfile) {
                  int od = open(outfile, O_WRONLY | O_CREAT | O_TRUNC, 0644);
                  if (od < 0) printf("  [dump] open(%s) FAIL errno=%d (%s)\n",
                                     outfile, errno, strerror(errno));
                  else {
                    size_t w = 0;
                    while (w < want) {
                      ssize_t c = write(od, (unsigned char *)map + w,
                                        want - w);
                      if (c <= 0) break;
                      w += (size_t)c;
                    }
                    close(od);
                    printf("  [dump] wrote %llu bytes to %s\n",
                           (unsigned long long)w, outfile);
                  }
                }
              }
              if (pfd >= 0) close(pfd);
              if (map != MAP_FAILED) munmap(map, want);
            }
          }
        }
      }
    }
  }

  if (dumbtest) {
    struct drm_mode_create_dumb cd;
    struct drm_mode_map_dumb md;
    k64 want;
    void *map = MAP_FAILED;
    memset(&cd, 0, sizeof(cd));
    cd.height = 2400; cd.width = 1080; cd.bpp = 32;
    if (ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &cd) != 0) {
      printf("[dumbtest] CREATE_DUMB FAIL errno=%d (%s)\n", errno,
             strerror(errno));
    } else {
      memset(&md, 0, sizeof(md));
      md.handle = cd.handle;
      printf("[dumbtest] handle=%u pitch=%u size=%llu\n", cd.handle, cd.pitch,
             (unsigned long long)cd.size);
      if (ioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &md) != 0) {
        printf("[dumbtest] MAP_DUMB FAIL errno=%d (%s)\n", errno,
               strerror(errno));
      } else {
        want = md.offset + cd.size;
        map = mmap(NULL, want, PROT_READ, MAP_SHARED, fd, md.offset);
        if (map == MAP_FAILED)
          printf("[dumbtest] mmap FAIL errno=%d (%s)\n", errno,
                 strerror(errno));
        else {
          printf("[dumbtest] mmap OK size=%llu map=%p\n",
                 (unsigned long long)want, map);
          hexdump((unsigned char *)map, cd.size, 128);
          stats((unsigned char *)map, cd.size);
          munmap(map, want);
        }
      }
    }
    {
      struct drm_mode_destroy_dumb dd;
      dd.handle = cd.handle;
      if (ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd) == 0)
        printf("[dumbtest] DESTROY_DUMB OK\n");
      else printf("[dumbtest] DESTROY_DUMB FAIL errno=%d (%s)\n", errno,
                  strerror(errno));
    }
  }

  close(fd);
  printf("VERDICT: DONE (see per-fb GETFB2/PRIME/mmap results; caller decides "
         "READBACK_OK vs READBACK_FAILED/UNSUPPORTED)\n");
  return 0;
}
