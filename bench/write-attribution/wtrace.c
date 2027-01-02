// #901 probe: per-path write-byte attribution without root.
// Interposes write/pwrite/writev/pwritev (+ close) via DYLD_INSERT_LIBRARIES,
// accumulates bytes per fd, folds into a per-path table on close, and a
// background thread dumps the cumulative per-path table every WTRACE_PERIOD
// seconds (fractional allowed) to $WTRACE_OUT.<pid> (one JSON object per line:
// {"t":..., "pid":..., "dropped":..., "paths":{path:[bytes,calls]}}), plus a
// final snapshot to $WTRACE_OUT.<pid>.exit.
//
// Accounting is lossless under concurrency (#901 SR-003): a close folds its
// descriptor's bytes into the live table under `mu`, and a snapshot copies the
// live table and adds the still-open descriptors while holding the same `mu`,
// so a fold can never land in a snapshot copy and vanish. A path that does not
// fit the table is counted in "dropped", which invalidates the evidence; it is
// never silently discarded. `selftest.py` is the regression for both.
//
// WAL frame log (#901 SR-014, spec §6.3 "Deletion receipts"): for a path that
// ends in "-wal", a 24-byte write at offset 32 + k x (P + 24) is a frame header
// and is logged as {t, path, frame, pgno, commit, salt} (frame = k + 1; P from
// the 32-byte WAL header the same process wrote at offset 0, else
// $WTRACE_WAL_PAGE, default 4096), and a 32-byte write at offset 0 as a WAL
// header record (frame 0, pgno = page size, commit = checkpoint sequence). The
// Every snapshot also carries "footprintPeak", this process's
// ri_lifetime_max_phys_footprint (RUSAGE_INFO_V4), so the exit snapshot of every
// process the interposer is loaded into - dashboards, catch-ups, hooks and the
// workers they launch - records its terminal high-water mark (spec §6.3).
// It also carries "diskioWritten", the process's ri_diskio_byteswritten at
// that moment (#939): the exit snapshot is taken in this library's destructor,
// after the interpreter's own exit handlers (a store's final checkpoint), so a
// physical-write total read from it ends at the same boundary as the logical
// per-path totals beside it.
// The records sit in a bounded ring (WTRACE_FRAME_RING entries, default 1<<20)
// flushed with every snapshot to $WTRACE_OUT.<pid>.frames (and at exit). A
// record that finds the ring full is counted in the snapshot's "framesDropped"
// and its 24 bytes in "dropped", so the evidence is invalid, never lost.
//
// Main-database page log (#939, opt-in with WTRACE_DBPAGES=1): for a path that
// ends in ".db", every write is logged as {t, path, pgno, n} in a second bounded
// ring (WTRACE_DBPAGE_RING entries, default 1<<21) flushed with every snapshot
// to $WTRACE_OUT.<pid>.dbpages (and at exit). A write of whole pages at a page
// boundary (page size $WTRACE_DB_PAGE, default 4096) becomes one record per page
// (pgno = offset / page + 1, n = page); any other write becomes one record with
// pgno 0 and its byte count. These are the checkpoint copies (WAL mode) or the
// in-place page writes (rollback journal) the WAL frame log cannot see. A record
// that finds the ring full is counted in "dbpagesDropped", which invalidates the
// per-page attribution; the per-path byte table is unaffected. Without the
// variable nothing changes: no record, no file, no "dbpagesDropped" key.
// With it, the WAL frame log also records every page-data write at a frame's
// data offset (32 + k x (P + 24) + 24, n = P) as {t, path, frame, "data": 1}.
// SQLite writes a frame as a 24-byte header then its page, but a transaction
// that outgrows the page cache overwrites an earlier frame's page in place (a
// data write with no header) and at commit rewrites only the 24-byte headers
// after the first overwritten frame (`walRewriteChecksums`), so per-object
// bytes are 24 per header record plus P per data record, never P + 24 per
// header record (`catchup_attrib.py`).
//
// Whole-run mode (#945, opt-in with WTRACE_RUN=1, `transcripts.py`). Without it
// nothing below happens. The frame log is off: its own bytes would count.
//   * $WTRACE_OUT.procs gets one line per event of every process: "fork" and
//     "start" (this library was loaded), "exec" and "spawn" (which program was
//     asked for) and "exit" (the final reading was taken, `_exit` included). A
//     process whose last event is not "exit" has no final reading.
//   * The final reading is taken after an fsync of everything this process
//     wrote and that still exists. The kernel charges a buffered write to
//     whoever pushes it out, and nobody when it does so by itself: without the
//     fsync up to 16 MB of a file are in no process's counter.
//   * Every snapshot has a "run" object: "locks" (each entry path, kind, count,
//     longest and total seconds, wall time at the end of the longest; what is
//     still held counts up to now), "logs" (the highest offset written in each
//     -wal and -journal file), "tempPeak" (the largest sum of the extents of the
//     open SQLite temporary files), "readPlain" and "readZst" (bytes read from
//     *.jsonl and *.jsonl.zst) and "denied". Lock kinds: "x" and "s" for an
//     exclusive and a shared flock, "w" for SQLite's own write lock (byte 120 of
//     -shm, RESERVED of a database with a rollback journal).
//   * WTRACE_DENY=FILE[:FILE...] lets every open of these files fail with
//     EACCES, as for a file without permissions.
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <pthread.h>
#include <sys/uio.h>
#include <sys/param.h>
#include <sys/time.h>
#include <stdatomic.h>
#include <libproc.h>
#include <sys/resource.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <stdarg.h>
#include <errno.h>
#include <spawn.h>
#include <time.h>

#define DYLD_INTERPOSE(_r, _e) \
  __attribute__((used)) static struct { const void *r; const void *e; } _interpose_##_e \
  __attribute__((section("__DATA,__interpose"))) = {(const void *)(unsigned long)&_r, (const void *)(unsigned long)&_e};

#define MAXFD 65536
static _Atomic unsigned long long fd_bytes[MAXFD];
static _Atomic unsigned long long fd_calls[MAXFD];
static volatile char fd_kind[MAXFD];  // 0 unknown, 1 sqlite temp, 2 other, 3 WAL, 4 main DB (#939, opt-in)
static volatile signed char fd_wal[MAXFD];  // WAL path slot of a kind-3 descriptor
static volatile signed char fd_db[MAXFD];   // DB path slot of a kind-4 descriptor (#939)

#define NWAL 32
struct frec { double t; unsigned int frame, pgno, commit, salt; int wal; int data; };
static char wal_paths[NWAL][MAXPATHLEN];   // guarded by fmu
static unsigned int wal_page[NWAL];        // page size learnt from the header
static int nwal;
static struct frec *ring;                  // guarded by fmu
static size_t ring_cap, ring_len;
static unsigned long long frames_dropped;  // guarded by fmu
// #939 main-database page log (opt-in, WTRACE_DBPAGES=1); all guarded by fmu.
#define NDB 32
struct drec { double t; unsigned int pgno, n; int db; };
static int dbpages_on;
static char db_paths[NDB][MAXPATHLEN];
static int ndb;
static unsigned int db_page = 4096;
static struct drec *dring;
static size_t dring_cap, dring_len;
static unsigned long long dbpages_dropped;
static pthread_mutex_t fmu = PTHREAD_MUTEX_INITIALIZER;
static unsigned int default_wal_page = 4096;
static __thread unsigned long long t_temp, t_other;
unsigned long long wtrace_thread_temp(void) { return t_temp; }
unsigned long long wtrace_thread_other(void) { return t_other; }

#define NPATH 8192
struct pent { char path[MAXPATHLEN]; unsigned long long bytes; unsigned long long calls; int used; };

// #945 whole-run mode.
static int run_on;
#define NDENY 16
static char deny[NDENY][MAXPATHLEN];
static int ndeny;
static _Atomic unsigned long long denied;
static _Atomic unsigned long long fd_read[MAXFD], fd_ext[MAXFD];
static _Atomic unsigned long long read_plain, read_zst;
static _Atomic long long temp_now, temp_peak;
#define NLOCK 256
struct lent { char path[MAXPATHLEN]; char kind; unsigned long long n; double longest, total, ended; };
static struct lent ltab[NLOCK];                 // guarded by lmu, as all of these
static int nlock;
static unsigned long long locks_dropped;
static short fd_flock[MAXFD], fd_wlock[MAXFD];  // 1 + slot in ltab while held
static double fd_flock_since[MAXFD], fd_wlock_since[MAXFD];
static pthread_mutex_t lmu = PTHREAD_MUTEX_INITIALIZER;
struct hent { char path[MAXPATHLEN]; unsigned long long hi; };
#define NLOG 128
static struct hent logs[NLOG];                  // guarded by lmu
static int nlogs;
static struct pent *ptab;    // live cumulative table; guarded by mu
static struct pent *snap;    // snapshot scratch; guarded by mu
static unsigned long long dropped;  // bytes that fit no table slot; guarded by mu
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static int ready;
static _Atomic int in_dump;  // test hook: 1 while a snapshot holds mu
static long pause_us;        // test hook: WTRACE_TEST_PAUSE_US, a pause inside the snapshot
int wtrace_in_dump(void) { return atomic_load(&in_dump); }

static unsigned long hstr(const char *s) { unsigned long h = 5381; int c; while ((c = *s++)) h = h * 33 + c; return h; }

// Caller holds mu.
static void padd(struct pent *tab, unsigned long long *drop, const char *p, unsigned long long b, unsigned long long c) {
  unsigned long h = hstr(p) % NPATH;
  for (int i = 0; i < NPATH; i++) {
    struct pent *e = &tab[(h + i) % NPATH];
    if (!e->used) { e->used = 1; strncpy(e->path, p, MAXPATHLEN - 1); e->bytes = b; e->calls = c; return; }
    if (strcmp(e->path, p) == 0) { e->bytes += b; e->calls += c; return; }
  }
  *drop += b;
}

static unsigned int be32(const unsigned char *b) { return ((unsigned)b[0] << 24) | ((unsigned)b[1] << 16) | ((unsigned)b[2] << 8) | b[3]; }

static double now_s(void) { struct timeval tv; gettimeofday(&tv, NULL); return tv.tv_sec + tv.tv_usec / 1e6; }

static void classify(int fd) {
  char p[MAXPATHLEN];
  if (fcntl(fd, F_GETPATH, p) != 0) { fd_kind[fd] = 2; return; }
  if (strstr(p, "etilqs_")) { fd_kind[fd] = 1; return; }
  size_t len = strlen(p);
  if (len > 4 && strcmp(p + len - 4, "-wal") == 0) {
    pthread_mutex_lock(&fmu);
    int slot = -1;
    for (int i = 0; i < nwal; i++) if (strcmp(wal_paths[i], p) == 0) { slot = i; break; }
    if (slot < 0 && nwal < NWAL) { slot = nwal++; strncpy(wal_paths[slot], p, MAXPATHLEN - 1); wal_page[slot] = 0; }
    pthread_mutex_unlock(&fmu);
    if (slot >= 0) { fd_wal[fd] = (signed char)slot; fd_kind[fd] = 3; return; }
  }
  if (dbpages_on && len > 3 && strcmp(p + len - 3, ".db") == 0) {
    pthread_mutex_lock(&fmu);
    int slot = -1;
    for (int i = 0; i < ndb; i++) if (strcmp(db_paths[i], p) == 0) { slot = i; break; }
    if (slot < 0 && ndb < NDB) { slot = ndb++; strncpy(db_paths[slot], p, MAXPATHLEN - 1); }
    pthread_mutex_unlock(&fmu);
    if (slot >= 0) { fd_db[fd] = (signed char)slot; fd_kind[fd] = 4; return; }
  }
  fd_kind[fd] = 2;
}

// #939: log one main-database write: one record per whole page at a page
// boundary, else one record with pgno 0 and the byte count.
static void dbrec(int fd, size_t n, off_t off) {
  int slot = fd_db[fd];
  double t = now_s();
  pthread_mutex_lock(&fmu);
  if (off >= 0 && n % db_page == 0 && off % db_page == 0) {
    for (size_t i = 0; i < n / db_page; i++) {
      if (dring && dring_len < dring_cap)
        dring[dring_len++] = (struct drec){t, (unsigned)(off / db_page) + 1 + (unsigned)i, db_page, slot};
      else dbpages_dropped++;
    }
  } else {
    if (dring && dring_len < dring_cap) dring[dring_len++] = (struct drec){t, 0, (unsigned)n, slot};
    else dbpages_dropped++;
  }
  pthread_mutex_unlock(&fmu);
}

// Log one WAL frame header (24 bytes) or WAL header (32 bytes at offset 0).
static void walrec(int fd, const void *buf, size_t n, off_t off) {
  const unsigned char *b = (const unsigned char *)buf;
  int slot = fd_wal[fd];
  pthread_mutex_lock(&fmu);
  unsigned int page = wal_page[slot] ? wal_page[slot] : default_wal_page;
  struct frec r;
  int keep = 0;
  if (n == 32 && off == 0) {
    wal_page[slot] = be32(b + 8);
    r = (struct frec){now_s(), 0, be32(b + 8), be32(b + 12), be32(b + 16), slot, 0};
    keep = 1;
  } else if (n == 24 && off >= 32 && (off - 32) % (page + 24) == 0) {
    r = (struct frec){now_s(), (unsigned)((off - 32) / (page + 24)) + 1, be32(b), be32(b + 4), be32(b + 8), slot, 0};
    keep = 1;
  } else if (dbpages_on && n == page && off >= 56 && (off - 56) % (page + 24) == 0) {
    // #939: a frame's page data; logged only with WTRACE_DBPAGES=1.
    r = (struct frec){now_s(), (unsigned)((off - 56) / (page + 24)) + 1, 0, 0, 0, slot, 1};
    keep = 1;
  }
  if (keep) {
    if (ring && ring_len < ring_cap) ring[ring_len++] = r;
    else { frames_dropped++; pthread_mutex_unlock(&fmu); pthread_mutex_lock(&mu); dropped += 24; pthread_mutex_unlock(&mu); return; }
  }
  pthread_mutex_unlock(&fmu);
}

// ── #945 whole-run mode ─────────────────────────────────────────────────────

static double mono_s(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1e9; }

static int ends(const char *s, const char *tail) {
  size_t a = strlen(s), b = strlen(tail);
  return a >= b && strcmp(s + a - b, tail) == 0;
}

// Caller holds lmu.
static int lock_slot(const char *path, char kind) {
  for (int i = 0; i < nlock; i++) if (ltab[i].kind == kind && strcmp(ltab[i].path, path) == 0) return i;
  if (nlock == NLOCK) { locks_dropped++; return -1; }
  strncpy(ltab[nlock].path, path, MAXPATHLEN - 1); ltab[nlock].kind = kind;
  return nlock++;
}

// Caller holds lmu.
static void lock_end(short *held, double *since) {
  if (!*held) return;
  struct lent *e = &ltab[*held - 1];
  double took = mono_s() - *since;
  e->total += took;
  if (took > e->longest) { e->longest = took; e->ended = now_s(); }
  *held = 0;
}

static void lock_take(int fd, char kind, short *held, double *since) {
  char p[MAXPATHLEN];
  if (fcntl(fd, F_GETPATH, p) != 0) return;
  if (kind == 'w' && ends(p, "-shm")) p[strlen(p) - 4] = 0;
  pthread_mutex_lock(&lmu);
  lock_end(held, since);
  int slot = lock_slot(p, kind);
  if (slot >= 0) { ltab[slot].n++; *since = mono_s(); *held = (short)(slot + 1); }
  pthread_mutex_unlock(&lmu);
}

static void lock_release(short *held, double *since) {
  pthread_mutex_lock(&lmu); lock_end(held, since); pthread_mutex_unlock(&lmu);
}

int my_flock(int fd, int op) {
  int r = flock(fd, op);
  if (run_on && r == 0 && fd >= 0 && fd < MAXFD) {
    if (op & LOCK_UN) lock_release(&fd_flock[fd], &fd_flock_since[fd]);
    else lock_take(fd, op & LOCK_EX ? 'x' : 's', &fd_flock[fd], &fd_flock_since[fd]);
  }
  return r;
}

static int covers(const struct flock *l, off_t byte) {
  return l->l_whence == SEEK_SET && l->l_start <= byte && (l->l_len == 0 || byte < l->l_start + l->l_len);
}

static void sqlite_lock(int fd, const struct flock *l) {
  char p[MAXPATHLEN];
  if (l->l_type == F_UNLCK && !fd_wlock[fd]) return;
  if (!covers(l, 120) && !covers(l, 0x40000001)) return;
  if (fcntl(fd, F_GETPATH, p) != 0) return;
  if (!covers(l, ends(p, "-shm") ? 120 : 0x40000001)) return;
  if (l->l_type == F_WRLCK) lock_take(fd, 'w', &fd_wlock[fd], &fd_wlock_since[fd]);
  else lock_release(&fd_wlock[fd], &fd_wlock_since[fd]);
}

int my_fcntl(int fd, int cmd, ...) {
  va_list ap; va_start(ap, cmd); void *arg = va_arg(ap, void *); va_end(ap);
  int r = fcntl(fd, cmd, arg);
  if (run_on && r != -1 && fd >= 0 && fd < MAXFD) switch (cmd) {
    case F_SETLK: case F_SETLKW: case F_SETLKWTIMEOUT:
#ifdef F_OFD_SETLK
    case F_OFD_SETLK: case F_OFD_SETLKW: case F_OFD_SETLKWTIMEOUT:
#endif
      sqlite_lock(fd, (const struct flock *)arg);
  }
  return r;
}

static void extent(int fd, unsigned long long end) {
  unsigned long long was = atomic_load(&fd_ext[fd]);
  while (end > was && !atomic_compare_exchange_weak(&fd_ext[fd], &was, end)) {}
  if (end <= was || fd_kind[fd] != 1) return;
  long long now = atomic_fetch_add(&temp_now, (long long)(end - was)) + (long long)(end - was);
  long long peak = atomic_load(&temp_peak);
  while (now > peak && !atomic_compare_exchange_weak(&temp_peak, &peak, now)) {}
}

// Caller holds lmu.
static void log_high(const char *path, unsigned long long hi) {
  if (!ends(path, "-wal") && !ends(path, "-journal")) return;
  for (int i = 0; i < nlogs; i++) if (strcmp(logs[i].path, path) == 0) { if (hi > logs[i].hi) logs[i].hi = hi; return; }
  if (nlogs == NLOG) { locks_dropped++; return; }
  strncpy(logs[nlogs].path, path, MAXPATHLEN - 1); logs[nlogs++].hi = hi;
}

// What ends with a descriptor. The caller is about to close it.
static void run_close(int fd) {
  if (fd_flock[fd]) lock_release(&fd_flock[fd], &fd_flock_since[fd]);
  if (fd_wlock[fd]) lock_release(&fd_wlock[fd], &fd_wlock_since[fd]);
  unsigned long long rd = atomic_exchange(&fd_read[fd], 0ULL), hi = atomic_exchange(&fd_ext[fd], 0ULL);
  if (hi && fd_kind[fd] == 1) atomic_fetch_sub(&temp_now, (long long)hi);
  char p[MAXPATHLEN];
  if ((!rd && !hi) || fcntl(fd, F_GETPATH, p) != 0) return;
  if (rd && ends(p, ".jsonl")) atomic_fetch_add(&read_plain, rd);
  if (rd && ends(p, ".jsonl.zst")) atomic_fetch_add(&read_zst, rd);
  if (hi) { pthread_mutex_lock(&lmu); log_high(p, hi); pthread_mutex_unlock(&lmu); }
}

ssize_t my_read(int fd, void *buf, size_t n) {
  ssize_t r = read(fd, buf, n);
  if (run_on && r > 0 && fd >= 0 && fd < MAXFD) atomic_fetch_add(&fd_read[fd], (unsigned long long)r);
  return r;
}
ssize_t my_pread(int fd, void *buf, size_t n, off_t o) {
  ssize_t r = pread(fd, buf, n, o);
  if (run_on && r > 0 && fd >= 0 && fd < MAXFD) atomic_fetch_add(&fd_read[fd], (unsigned long long)r);
  return r;
}

static int is_denied(const char *path) {
  if (!ndeny || !path) return 0;
  const char *name = strrchr(path, '/'); name = name ? name + 1 : path;
  for (int i = 0; i < ndeny; i++) {
    if (strcmp(strrchr(deny[i], '/') + 1, name) != 0) continue;
    char real[MAXPATHLEN];
    int saved = errno;
    int same = realpath(path, real) != NULL && strcmp(real, deny[i]) == 0;
    errno = saved;
    if (same) { atomic_fetch_add(&denied, 1ULL); errno = EACCES; return 1; }
  }
  return 0;
}

int my_open(const char *path, int flags, ...) {
  int mode = 0;
  if (flags & O_CREAT) { va_list ap; va_start(ap, flags); mode = va_arg(ap, int); va_end(ap); }
  return is_denied(path) ? -1 : open(path, flags, mode);
}

// One event of this family. Also called between fork and exec: only calls that
// take no lock another thread could hold.
static void event(const char *what, int pid, const char *program, char *const argv[]) {
  const char *out = getenv("WTRACE_OUT");
  if (!run_on || !out) return;
  char path[MAXPATHLEN], line[2048], words[1024] = "";
  size_t at = 0;
  for (int i = 0; argv && argv[i] && i < 12; i++) {
    if (at + 2 < sizeof words) { if (at) words[at++] = ' '; }
    for (const char *c = argv[i]; *c && at + 2 < sizeof words; c++)
      words[at++] = (*c == '"' || *c == '\\' || (unsigned char)*c < 32) ? '?' : *c;
    words[at] = 0;
  }
  snprintf(path, sizeof path, "%s.procs", out);
  int n = snprintf(line, sizeof line, "{\"ev\":\"%s\",\"t\":%.6f,\"pid\":%d,\"ppid\":%d,\"program\":\"%s\",\"args\":\"%s\"}\n",
                   what, now_s(), pid, getppid(), program ? program : "", words);
  int saved = errno;
  int fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
  if (fd >= 0) { write(fd, line, (size_t)n); close(fd); }
  errno = saved;
}

int my_execve(const char *path, char *const argv[], char *const envp[]) { event("exec", getpid(), path, argv); return execve(path, argv, envp); }
int my_execv(const char *path, char *const argv[]) { event("exec", getpid(), path, argv); return execv(path, argv); }
int my_posix_spawn(pid_t *pid, const char *path, const posix_spawn_file_actions_t *fa, const posix_spawnattr_t *at, char *const argv[], char *const envp[]) {
  pid_t mine; int r = posix_spawn(&mine, path, fa, at, argv, envp);
  if (r == 0) { event("spawn", mine, path, argv); if (pid) *pid = mine; }
  return r;
}
int my_posix_spawnp(pid_t *pid, const char *path, const posix_spawn_file_actions_t *fa, const posix_spawnattr_t *at, char *const argv[], char *const envp[]) {
  pid_t mine; int r = posix_spawnp(&mine, path, fa, at, argv, envp);
  if (r == 0) { event("spawn", mine, path, argv); if (pid) *pid = mine; }
  return r;
}

static inline void wacct_at(int fd, const void *buf, ssize_t n, off_t off) {
  if (n > 0 && fd >= 0 && fd < MAXFD) {
    atomic_fetch_add(&fd_bytes[fd], (unsigned long long)n); atomic_fetch_add(&fd_calls[fd], 1ULL);
    if (!fd_kind[fd]) classify(fd);
    if (run_on) { off_t at = off >= 0 ? off + n : lseek(fd, 0, SEEK_CUR); if (at > 0) extent(fd, (unsigned long long)at); }
    if (fd_kind[fd] == 1) t_temp += (unsigned long long)n; else t_other += (unsigned long long)n;
    if (fd_kind[fd] == 3 && !run_on && buf && off >= 0 && (n == 24 || n == 32 || (dbpages_on && n > 32))) walrec(fd, buf, (size_t)n, off);
    if (fd_kind[fd] == 4) dbrec(fd, (size_t)n, off);
  }
}

static inline void wacct(int fd, ssize_t n) { wacct_at(fd, NULL, n, -1); }

static void fold(int fd) {
  if (!ready || fd < 0 || fd >= MAXFD) return;
  char p[MAXPATHLEN];
  if (fcntl(fd, F_GETPATH, p) != 0) snprintf(p, sizeof p, "<fd%d>", fd);
  pthread_mutex_lock(&mu);
  unsigned long long b = atomic_exchange(&fd_bytes[fd], 0ULL);
  unsigned long long c = atomic_exchange(&fd_calls[fd], 0ULL);
  if (b) padd(ptab, &dropped, p, b, c);
  pthread_mutex_unlock(&mu);
}

ssize_t my_write(int fd, const void *buf, size_t n) {
  ssize_t r = write(fd, buf, n);
  off_t end = (r == 24 || r == 32) ? lseek(fd, 0, SEEK_CUR) : -1;
  wacct_at(fd, buf, r, end >= 0 ? end - r : -1); return r;
}
ssize_t my_pwrite(int fd, const void *buf, size_t n, off_t o) { ssize_t r = pwrite(fd, buf, n, o); wacct_at(fd, buf, r, o); return r; }
ssize_t my_writev(int fd, const struct iovec *v, int c) { ssize_t r = writev(fd, v, c); wacct(fd, r); return r; }
ssize_t my_pwritev(int fd, const struct iovec *v, int c, off_t o) { ssize_t r = pwritev(fd, v, c, o); wacct(fd, r); return r; }
int my_close(int fd) { if (run_on && fd >= 0 && fd < MAXFD) run_close(fd); fold(fd); if (fd >= 0 && fd < MAXFD) { fd_kind[fd] = 0; fd_wal[fd] = 0; fd_db[fd] = 0; } return close(fd); }
DYLD_INTERPOSE(my_write, write)
DYLD_INTERPOSE(my_pwrite, pwrite)
DYLD_INTERPOSE(my_writev, writev)
DYLD_INTERPOSE(my_pwritev, pwritev)
DYLD_INTERPOSE(my_close, close)
DYLD_INTERPOSE(my_flock, flock)
DYLD_INTERPOSE(my_fcntl, fcntl)
DYLD_INTERPOSE(my_read, read)
DYLD_INTERPOSE(my_pread, pread)
DYLD_INTERPOSE(my_open, open)
DYLD_INTERPOSE(my_execve, execve)
DYLD_INTERPOSE(my_execv, execv)
DYLD_INTERPOSE(my_posix_spawn, posix_spawn)
DYLD_INTERPOSE(my_posix_spawnp, posix_spawnp)

// The "run" object of a snapshot.
static void dump_run(FILE *f) {
  unsigned long long plain = atomic_load(&read_plain), zst = atomic_load(&read_zst);
  char p[MAXPATHLEN];
  pthread_mutex_lock(&lmu);
  for (int fd = 0; fd < MAXFD; fd++) {
    unsigned long long rd = atomic_load(&fd_read[fd]), hi = atomic_load(&fd_ext[fd]);
    if ((!rd && !hi) || fcntl(fd, F_GETPATH, p) != 0) continue;
    if (rd && ends(p, ".jsonl")) plain += rd;
    if (rd && ends(p, ".jsonl.zst")) zst += rd;
    if (hi) log_high(p, hi);
  }
  fprintf(f, ",\"run\":{\"tempPeak\":%lld,\"readPlain\":%llu,\"readZst\":%llu,\"denied\":%llu,\"lost\":%llu,\"locks\":[",
          atomic_load(&temp_peak), plain, zst, atomic_load(&denied), locks_dropped);
  double now = mono_s();
  for (int i = 0; i < nlock; i++) {
    double longest = ltab[i].longest, total = ltab[i].total, ended = ltab[i].ended;
    for (int fd = 0; fd < MAXFD; fd++) {
      double took = fd_flock[fd] == i + 1 ? now - fd_flock_since[fd] : fd_wlock[fd] == i + 1 ? now - fd_wlock_since[fd] : 0;
      total += took;
      if (took > longest) { longest = took; ended = now_s(); }
    }
    fprintf(f, "%s[\"%s\",\"%c\",%llu,%.6f,%.6f,%.6f]", i ? "," : "", ltab[i].path, ltab[i].kind, ltab[i].n, longest, total, ended);
  }
  fprintf(f, "],\"logs\":{");
  for (int i = 0; i < nlogs; i++) fprintf(f, "%s\"%s\":%llu", i ? "," : "", logs[i].path, logs[i].hi);
  fprintf(f, "}}");
  pthread_mutex_unlock(&lmu);
}

// Push out what this process wrote, so that its counter has it.
static void flush_written(void) {
  for (int fd = 0; fd < MAXFD; fd++) if (atomic_load(&fd_bytes[fd]) && fd_kind[fd] != 1) fsync(fd);
  for (int i = 0; i < NPATH; i++) if (ptab[i].used && !strstr(ptab[i].path, "etilqs_")) {
    int fd = open(ptab[i].path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd >= 0) { fsync(fd); close(fd); }
  }
}
// The same for a part of a run that ends in the middle of a process.
void wtrace_flush(void) { pthread_mutex_lock(&mu); flush_written(); pthread_mutex_unlock(&mu); }

static void dump(FILE *f) {
  // Snapshot = live table + still-open descriptors, built entirely under mu.
  pthread_mutex_lock(&mu);
  atomic_store(&in_dump, 1);
  memcpy(snap, ptab, sizeof(struct pent) * NPATH);
  unsigned long long drop = dropped;
  for (int fd = 0; fd < MAXFD; fd++) {
    unsigned long long b = atomic_load(&fd_bytes[fd]);
    if (!b) continue;
    char p[MAXPATHLEN];
    if (fcntl(fd, F_GETPATH, p) != 0) snprintf(p, sizeof p, "<fd%d>", fd);
    padd(snap, &drop, p, b, atomic_load(&fd_calls[fd]));
  }
  if (pause_us > 0) usleep((useconds_t)pause_us);
  struct timeval tv; gettimeofday(&tv, NULL);
  pthread_mutex_lock(&fmu);
  unsigned long long fdrop = frames_dropped;
  unsigned long long ddrop = dbpages_dropped;
  pthread_mutex_unlock(&fmu);
  struct rusage_info_v4 ri;
  int ri_ok = proc_pid_rusage(getpid(), RUSAGE_INFO_V4, (rusage_info_t *)&ri) == 0;
  long long peak = ri_ok ? (long long)ri.ri_lifetime_max_phys_footprint : -1;
  long long diskio = ri_ok ? (long long)ri.ri_diskio_byteswritten : -1;
  fprintf(f, "{\"t\":%ld.%06d,\"pid\":%d,\"dropped\":%llu,\"framesDropped\":%llu,", (long)tv.tv_sec, (int)tv.tv_usec, getpid(), drop, fdrop);
  if (dbpages_on) fprintf(f, "\"dbpagesDropped\":%llu,", ddrop);
  fprintf(f, "\"footprintPeak\":%lld,\"diskioWritten\":%lld,\"paths\":{", peak, diskio);
  int first = 1;
  for (int i = 0; i < NPATH; i++) if (snap[i].used) {
    fprintf(f, "%s\"%s\":[%llu,%llu]", first ? "" : ",", snap[i].path, snap[i].bytes, snap[i].calls); first = 0;
  }
  fprintf(f, "}");
  if (run_on) dump_run(f);
  fprintf(f, "}\n");
  atomic_store(&in_dump, 0);
  pthread_mutex_unlock(&mu);
  fflush(f);
}

// Append the ring's records to `f` (JSON lines) and empty it.
static void flush_frames(FILE *f) {
  pthread_mutex_lock(&fmu);
  for (size_t i = 0; i < ring_len; i++) {
    struct frec *r = &ring[i];
    if (r->data)
      fprintf(f, "{\"t\":%.6f,\"path\":\"%s\",\"frame\":%u,\"data\":1}\n",
              r->t, wal_paths[r->wal], r->frame);
    else
      fprintf(f, "{\"t\":%.6f,\"path\":\"%s\",\"frame\":%u,\"pgno\":%u,\"commit\":%u,\"salt\":%u}\n",
              r->t, wal_paths[r->wal], r->frame, r->pgno, r->commit, r->salt);
  }
  ring_len = 0;
  pthread_mutex_unlock(&fmu);
  fflush(f);
}

// #939: append the DB page ring's records to `f` (JSON lines) and empty it.
static void flush_dbpages(FILE *f) {
  pthread_mutex_lock(&fmu);
  for (size_t i = 0; i < dring_len; i++) {
    struct drec *r = &dring[i];
    fprintf(f, "{\"t\":%.6f,\"path\":\"%s\",\"pgno\":%u,\"n\":%u}\n",
            r->t, db_paths[r->db], r->pgno, r->n);
  }
  dring_len = 0;
  pthread_mutex_unlock(&fmu);
  fflush(f);
}

// Test hook: one snapshot appended to `path`. Returns 0 on success.
int wtrace_dump_to(const char *path) {
  FILE *f = fopen(path, "a"); if (!f) return -1; dump(f); fclose(f); return 0;
}

// Test hook: flush the frame ring to `path`. Returns 0 on success.
int wtrace_frames_to(const char *path) {
  FILE *f = fopen(path, "a"); if (!f) return -1; flush_frames(f); fclose(f); return 0;
}

// Test hook: resize (and empty) the frame ring.
void wtrace_set_frame_ring(size_t cap) {
  pthread_mutex_lock(&fmu);
  free(ring); ring = calloc(cap ? cap : 1, sizeof(struct frec)); ring_cap = ring ? cap : 0; ring_len = 0; frames_dropped = 0;
  pthread_mutex_unlock(&fmu);
}

static void *dumper(void *arg) {
  const char *out = getenv("WTRACE_OUT");
  double period = getenv("WTRACE_PERIOD") ? atof(getenv("WTRACE_PERIOD")) : 5.0;
  if (period <= 0) period = 5.0;
  char path[MAXPATHLEN]; snprintf(path, sizeof path, "%s.%d", out, getpid());
  char fpath[MAXPATHLEN]; snprintf(fpath, sizeof fpath, "%s.%d.frames", out, getpid());
  char dpath[MAXPATHLEN]; snprintf(dpath, sizeof dpath, "%s.%d.dbpages", out, getpid());
  FILE *f = fopen(path, "a");
  FILE *ff = run_on ? NULL : fopen(fpath, "a");
  FILE *df = dbpages_on ? fopen(dpath, "a") : NULL;
  if (!f || (!ff && !run_on) || (dbpages_on && !df)) return NULL;  // no trace file: the analyzer refuses the run
  for (;;) { usleep((useconds_t)(period * 1e6)); if (ff) flush_frames(ff); if (df) flush_dbpages(df); dump(f); }
  return NULL;
}

static int final_done;

__attribute__((destructor)) static void fini(void) {
  const char *out = getenv("WTRACE_OUT"); if (!out) return;
  if (run_on) {
    if (final_done) return;
    final_done = 1;
    wtrace_flush();
    char path[MAXPATHLEN]; snprintf(path, sizeof path, "%s.%d.exit", out, getpid());
    FILE *f = fopen(path, "a"); if (!f) return;
    dump(f); fclose(f);
    event("exit", getpid(), NULL, NULL);
    return;
  }
  char fpath[MAXPATHLEN]; snprintf(fpath, sizeof fpath, "%s.%d.frames", out, getpid());
  FILE *ff = fopen(fpath, "a"); if (ff) { flush_frames(ff); fclose(ff); }
  if (dbpages_on) {
    char dpath[MAXPATHLEN]; snprintf(dpath, sizeof dpath, "%s.%d.dbpages", out, getpid());
    FILE *df = fopen(dpath, "a"); if (df) { flush_dbpages(df); fclose(df); }
  }
  char path[MAXPATHLEN]; snprintf(path, sizeof path, "%s.%d.exit", out, getpid());
  FILE *f = fopen(path, "a"); if (!f) return; dump(f); fclose(f);
}

// Fork safety: a child forked while another thread holds `mu` or `fmu` would
// inherit the held lock and deadlock in the interposed close() that Python's
// subprocess (close_fds) calls between fork and exec. Take both locks in their
// nesting order (mu, then fmu, as dump() does) before fork, and release them in
// the parent and in the child, whose forking thread owns the copies.
static void atfork_prepare(void) { pthread_mutex_lock(&mu); pthread_mutex_lock(&fmu); pthread_mutex_lock(&lmu); }
static void atfork_release(void) { pthread_mutex_unlock(&lmu); pthread_mutex_unlock(&fmu); pthread_mutex_unlock(&mu); }

// A child that does not exec would count its parent's bytes and locks again.
static void atfork_child(void) {
  if (run_on) {
    for (int fd = 0; fd < MAXFD; fd++) {
      if (atomic_load(&fd_bytes[fd])) { atomic_store(&fd_bytes[fd], 0ULL); atomic_store(&fd_calls[fd], 0ULL); }
      if (atomic_load(&fd_read[fd])) atomic_store(&fd_read[fd], 0ULL);
      if (atomic_load(&fd_ext[fd])) atomic_store(&fd_ext[fd], 0ULL);
      if (fd_flock[fd]) fd_flock[fd] = 0;
      if (fd_wlock[fd]) fd_wlock[fd] = 0;
    }
    for (int i = 0; i < NPATH; i++) if (ptab[i].used) memset(&ptab[i], 0, sizeof ptab[i]);
    memset(ltab, 0, sizeof(struct lent) * (size_t)nlock); nlock = 0;
    memset(logs, 0, sizeof(struct hent) * (size_t)nlogs); nlogs = 0;
    atomic_store(&temp_now, 0); atomic_store(&temp_peak, 0);
    atomic_store(&read_plain, 0ULL); atomic_store(&read_zst, 0ULL); atomic_store(&denied, 0ULL);
    dropped = locks_dropped = 0;
    final_done = 0;
  }
  atfork_release();
  event("fork", getpid(), NULL, NULL);
}

// `os._exit` runs no destructor.
__attribute__((noreturn)) void my__exit(int code) { if (run_on) fini(); _exit(code); }
DYLD_INTERPOSE(my__exit, _exit)

__attribute__((constructor)) static void init(void) {
  pthread_atfork(atfork_prepare, atfork_release, atfork_child);
  run_on = getenv("WTRACE_RUN") && strcmp(getenv("WTRACE_RUN"), "1") == 0;
  for (const char *at = run_on ? getenv("WTRACE_DENY") : NULL; at && *at && ndeny < NDENY;) {
    size_t len = strcspn(at, ":");
    char one[MAXPATHLEN];
    snprintf(one, sizeof one, "%.*s", (int)len, at);
    if (realpath(one, deny[ndeny])) ndeny++;
    at += len + (at[len] == ':');
  }
  ptab = calloc(NPATH, sizeof(struct pent));
  snap = calloc(NPATH, sizeof(struct pent));
  pause_us = getenv("WTRACE_TEST_PAUSE_US") ? atol(getenv("WTRACE_TEST_PAUSE_US")) : 0;
  if (getenv("WTRACE_WAL_PAGE")) default_wal_page = (unsigned)atol(getenv("WTRACE_WAL_PAGE"));
  ring_cap = getenv("WTRACE_FRAME_RING") ? (size_t)atol(getenv("WTRACE_FRAME_RING")) : ((size_t)1 << 20);
  ring = calloc(ring_cap ? ring_cap : 1, sizeof(struct frec));
  if (!ring) ring_cap = 0;
  dbpages_on = getenv("WTRACE_DBPAGES") && strcmp(getenv("WTRACE_DBPAGES"), "1") == 0;
  if (dbpages_on) {
    if (getenv("WTRACE_DB_PAGE")) db_page = (unsigned)atol(getenv("WTRACE_DB_PAGE"));
    if (!db_page) db_page = 4096;
    dring_cap = getenv("WTRACE_DBPAGE_RING") ? (size_t)atol(getenv("WTRACE_DBPAGE_RING")) : ((size_t)1 << 21);
    dring = calloc(dring_cap ? dring_cap : 1, sizeof(struct drec));
    if (!dring) dring_cap = 0;
  }
  ready = 1;
  event("start", getpid(), NULL, NULL);
  if (getenv("WTRACE_OUT")) { pthread_t t; pthread_create(&t, NULL, dumper, NULL); pthread_detach(t); }
}
