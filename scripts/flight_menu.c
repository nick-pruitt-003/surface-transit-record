/* Flight menu for ride_search, in C. menu.c cannot run this search: its collected set is one uint64
   (48 states) and its sort key is slack. A flight run has 197 states and ranks by --order states.

   Same idea as menu.c: generate every legal next ride and keep only the best `width`. Nothing outside
   that is allocated. Mirrors ride_search.rides_from under BUS48_FLIGHTS (the cap-is-not-None branch, no
   Menu/dedupe, no city hops) and sort_opts with order='states':

     (0 if (trip, alight) is a goal else 1,  1 if the option collects nothing new else 0 when split is on,
      -new states,  arrival time,  generation order)

   A flight claims only the country where you get off. When that country is new the option is offered
   twice: landside, ready claim_extra after landing, holding the country, and airside at landing, holding
   nothing. A drive (and a rail trip, which the router marks as a drive) is one chain: every departure of
   chain_of[trip] is the same road, so only the first one that passes the connection rule is offered.
   Flights have chain_of -1.

   Countries are four uint64 words, bit y in word y>>6. Build:
     cc -O3 -shared -fPIC flight_menu.c -o flight_menu.so
*/
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

#define MW 4

typedef struct {
    int k1, k2, k3;
    double at;
    long long gen;
    int to, trip, walk, k, kk;
    uint64_t got[MW];
} Cand;

static int has_bit(const uint64_t *m, int b) {
    return (m[b >> 6] >> (b & 63)) & 1ULL;
}

static void set_bit(uint64_t *m, int b) {
    m[b >> 6] |= 1ULL << (b & 63);
}

static int n_new(const uint64_t *got, const uint64_t *col) {
    int n = 0;
    for (int i = 0; i < MW; i++) n += __builtin_popcountll(got[i] & ~col[i]);
    return n;
}

/* a ranks before b. Earlier generation wins a tie, which is Python's stable sort. */
static int better(const Cand *a, const Cand *b) {
    if (a->k1 != b->k1) return a->k1 < b->k1;
    if (a->k2 != b->k2) return a->k2 < b->k2;
    if (a->k3 != b->k3) return a->k3 < b->k3;
    if (a->at != b->at) return a->at < b->at;
    return a->gen < b->gen;
}

static int keep_top(Cand *top, int n, int w, const Cand *c) {
    if (n == w && !better(c, &top[n - 1])) return n;
    int i = (n < w) ? n : w - 1;
    while (i > 0 && better(c, &top[i - 1])) { top[i] = top[i - 1]; i--; }
    top[i] = *c;
    return n < w ? n + 1 : n;
}

/* Some owed state other than those in `got` can no longer be collected from `to` at `at`. */
static int owed_closed(double at, int to, const uint64_t *got, const uint64_t *col,
                       const double *L, int n_stops, int n_states) {
    for (int y = 0; y < n_states; y++) {
        if (has_bit(col, y) || has_bit(got, y)) continue;
        if (at > L[(size_t)y * (size_t)n_stops + to]) return 1;
    }
    return 0;
}

static void rank_of(Cand *c, int key, int to, const uint64_t *got, const uint64_t *col,
                    int n_goal, const int *goal_trip, const int *goal_stop, int split) {
    int nn = n_new(got, col);
    memcpy(c->got, got, sizeof c->got);
    c->k3 = -nn;
    c->k2 = (split && nn == 0) ? 1 : 0;
    c->k1 = 0;
    if (n_goal) {
        c->k1 = 1;
        for (int g = 0; g < n_goal; g++)
            if (goal_trip[g] == key && goal_stop[g] == to) { c->k1 = 0; break; }
    }
    c->to = to;
    c->trip = key;
}

int flight_menu_top(
    int s, double t, int aboard, int next_ab, int ground, int sp_ok,
    const uint64_t *collected,
    int n_stops, int n_states, int n_trips,
    const int *bptr, const int *bconn, const double *bdep,
    const int *tptr, const int *tconn, const int *conn_pos,
    const int *ctrip, const int *cto, const double *arr, const double *dep, const int *state,
    const unsigned char *is_drive, const int *chain_of,
    const int *fptr, const int *fto, const double *fw,
    const int *wptr, const int *wy, const double *ww,
    const double *L, const double *L_end, const double *cap,
    double horizon, double min_transfer, double claim_extra, int split,
    int n_goal, const int *goal_trip, const int *goal_stop,
    int width, int *seen_stamp, int *chain_stamp, int stamp,
    int *o_to, double *o_at, int *o_trip, uint64_t *o_got,
    int *o_walk, int *o_k, int *o_kk, long long *o_total)
{
    (void)n_trips;
    if (o_total) *o_total = 0;
    if (n_states > MW * 64) return -2;
    if (width < 1) return 0;
    Cand *top = (Cand *)malloc(sizeof(Cand) * (size_t)width);
    if (!top) return -1;
    int n = 0;
    long long gen = 0;
    int stmp = stamp;
    int nfoot = fptr[s + 1] - fptr[s];
    for (int e = -1; e < nfoot; e++) {
        stmp++;                                         /* fresh seen-set per neighbour, including empty ones */
        int j = (e < 0) ? s : fto[fptr[s] + e];
        double wlk = (e < 0) ? 0.0 : fw[fptr[s] + e];
        double t_ok = t + wlk;
        int lo = bptr[j], hi = bptr[j + 1];
        if (lo == hi) continue;
        int a = lo, b = hi;
        while (a < b) { int m = (a + b) >> 1; if (bdep[m] < t_ok) a = m + 1; else b = m; }
        double tend = t_ok + horizon;
        for (int i = a; i < hi && bdep[i] <= tend; i++) {
            int k = bconn[i];
            int key = ctrip[k];
            int drive = is_drive[key];
            int ch = chain_of[key];
            if (drive && ch >= 0) { if (chain_stamp[ch] == stmp) continue; }
            else if (seen_stamp[key] == stmp) continue;
            /* Mark the chain only once a departure is actually boardable. An earlier one that misses the
               connection minimum must not hide a later one. Same rule as rides_from's seen.add. */
            int same_ac = (j == s) && (key == aboard || key == next_ab);
            if (same_ac && sp_ok) {
                /* aboard, or reboarding under the same-plane clause: no further gap */
            } else if (drive && ground) {
                /* already on the ground: the first drive at or after t_ok */
            } else if (dep[k] < t_ok + min_transfer) continue;
            if (drive && ch >= 0) chain_stamp[ch] = stmp;
            else seen_stamp[key] = stmp;

            uint64_t acc[MW];
            memset(acc, 0, sizeof acc);
            int acc_fresh = 0;
            int flight = !drive;
            for (int q = tptr[key] + conn_pos[k]; q < tptr[key + 1]; q++) {
                int kk = tconn[q];
                int to = cto[kk];
                int st = state[to];
                double at = arr[kk];
                uint64_t got[MW];
                int fresh;
                if (flight) {
                    memset(got, 0, sizeof got);
                    fresh = 0;
                    if (st >= 0 && st < n_states) {
                        set_bit(got, st);
                        fresh = !has_bit(collected, st);
                    }
                } else {
                    if (st >= 0 && st < n_states) {
                        set_bit(acc, st);
                        if (!has_bit(collected, st)) acc_fresh = 1;
                    }
                    memcpy(got, acc, sizeof got);
                    fresh = acc_fresh;
                }
                if (!fresh) {
                    if (at > cap[to]) continue;
                } else {
                    if (at > cap[to] && owed_closed(at, to, got, collected, L, n_stops, n_states)) continue;
                    if (at > L_end[to]) continue;
                }
                if (flight && fresh) {
                    Cand c;
                    rank_of(&c, key, to, got, collected, n_goal, goal_trip, goal_stop, split);
                    c.at = at + claim_extra; c.walk = -1; c.k = k; c.kk = kk; c.gen = gen++;
                    n = keep_top(top, n, width, &c);
                    uint64_t none[MW];
                    memset(none, 0, sizeof none);
                    rank_of(&c, key, to, none, collected, n_goal, goal_trip, goal_stop, split);
                    c.at = at; c.walk = -1; c.k = k; c.kk = kk; c.gen = gen++;
                    n = keep_top(top, n, width, &c);
                } else {
                    Cand c;
                    rank_of(&c, key, to, got, collected, n_goal, goal_trip, goal_stop, split);
                    c.at = at; c.walk = -1; c.k = k; c.kk = kk; c.gen = gen++;
                    n = keep_top(top, n, width, &c);
                }
                /* Walk-ins use the ride's own got (the claimed country, not the empty airside set). */
                for (int e2 = wptr[to]; e2 < wptr[to + 1]; e2++) {
                    int y = wy[e2];
                    if (y < 0 || y >= n_states) continue;
                    if (has_bit(got, y) || has_bit(collected, y)) continue;
                    double at2 = at + 2.0 * ww[e2];
                    /* L[y][to] is tested at `at`, before the walk; the end and every other owed state at at2. */
                    if (at2 > L_end[to] || at > L[(size_t)y * (size_t)n_stops + to]) continue;
                    if (at2 > cap[to]) {
                        int bad = 0;
                        for (int z = 0; z < n_states; z++) {
                            if (z == y || has_bit(collected, z) || has_bit(got, z)) continue;
                            if (at2 > L[(size_t)z * (size_t)n_stops + to]) { bad = 1; break; }
                        }
                        if (bad) continue;
                    }
                    uint64_t wg[MW];
                    memcpy(wg, got, sizeof wg);
                    set_bit(wg, y);
                    Cand c;
                    rank_of(&c, key, to, wg, collected, n_goal, goal_trip, goal_stop, split);
                    c.at = at2; c.walk = y; c.k = k; c.kk = kk; c.gen = gen++;
                    n = keep_top(top, n, width, &c);
                }
            }
        }
    }
    for (int i = 0; i < n; i++) {
        o_to[i] = top[i].to; o_at[i] = top[i].at; o_trip[i] = top[i].trip;
        memcpy(o_got + (size_t)i * MW, top[i].got, sizeof top[i].got);
        o_walk[i] = top[i].walk; o_k[i] = top[i].k; o_kk[i] = top[i].kk;
    }
    if (o_total) *o_total = gen;
    free(top);
    return n;
}
