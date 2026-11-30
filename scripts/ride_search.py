"""Search the rides themselves: stand at a stop at a time, look at what leaves, take one, backtrack when it cannot win.

  forward:   python3 ride_search.py --start "Huntington Bus Stop" --at 2026-11-05T00:54 --tz America/New_York
  backward:  python3 ride_search.py --end VT --by 2026-11-14T22:14 --tz America/New_York --dir backward

This is a different space from build_backward and dfs_backward, which both search orderings of the 48 states
and pick stops afterwards. That abstraction is where their trouble came from: branching is the topk of 6, the
leftover estimate has to price a set of states with no idea where or when you are, and every version of that
estimate failed (HANDOFF sections 9 and 11).

Here a node is a place and a time and what has been collected, and the menu is what actually departs. Measured
along the reference route (`branching.py`), that menu has a median of 2 useful services and is empty at ten of
its thirty-nine points, where the next move is forced. Nothing is aggregated and there is no leftover estimate
at all: a branch dies when the time it has spent already passes the limit, which needs no heuristic to be
correct, plus dominance, which is exact.

  --states N   only require the first N states the search happens to collect, for validating on a small case
"""
import argparse, bisect, os, pickle, sys, time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import NamedTuple
import numpy as np
from time_router import TimeRouter, load_feeds, cached_router, MIN_TRANSFER, N_STATES, WALK_MAX_KM
import backward as B
from common import ABBR
# BUS48_FLIGHTS=1: the every-country rules (hfcyttec/flight_router.py builds the router). A flight claims only the
# country you get off in; claiming means going landside, so the option is ready CLAIM_EXTRA after landing and a
# flight after it needs MIN_TRANSFER more (the rules' 60 min claim connection), while a drive can start at once;
# re-boarding the same aircraft after a claim (the same-plane clause) only at airports R.same_plane allows.
# Drives are trips and credit every country they stop in, as a bus does. Off, nothing below changes.
FLIGHTS = os.environ.get('BUS48_FLIGHTS') == '1'
CLAIM_EXTRA = int(os.environ.get('BUS48_CLAIM_EXTRA', 30)) * 60   # minutes on the ground a claim adds (rules: 60 - 30)


class Opt(NamedTuple):
    """One thing the chain can do next: ride somewhere, and possibly step over a state line on foot there.

    `walk` is its own field because hiding it anywhere else has cost this project eight bugs. It was first
    absent entirely, so states taken on foot were never collected; then credited free at every stop a ride
    passed, so the search invented routes; then smuggled into the trip slot as a marker, where `trip` was
    sometimes a trip and sometimes not, and every reader that assumed moves are rides had a silent hole.

    A ride is (board, alight, trip, time) and the whole codebase speaks that grammar. A walk-in is getting
    off, leaving the network on foot, coming back, and holding a state never ridden to. It does not fit, and
    dressing it as a ride does not make it fit, it only moves the misfit somewhere nobody is looking. Here
    `trip` is always a trip and `walk` is always the state walked into or None, so a reader that ignores
    `walk` is visibly ignoring it rather than accidentally not seeing it.
    """
    stop: int           # where this move leaves you (forward) or picks you up (backward)
    time: float         # when, already including both directions of any walk
    trip: object        # the trip ridden, never a marker
    got: frozenset      # states this move collects, including the walked-into one
    walk: object = None # the state stepped into on foot, or None
    seg: tuple = ()     # (boarding connection, alighting connection): the exact stretch of the trip that
                        # was ridden. Not the node's stop, because rides_from boards at footpath neighbours
                        # of where the chain stands and rides_into drops it at one, so a leg taken after a
                        # walk names a stop its own trip never visits. And not the endpoint stops either,
                        # because a looping trip visits a stop twice and matching by stop starts and stops
                        # at the first occurrence, crediting the wrong stretch. Local transit loops, and
                        # local transit is what this route cannot do without.
    legs: tuple = ()    # --city-hop only: the real city-transit rides of a one-move city journey, as path
                        # tuples (trip, from, to, t, at, walk, seg). Empty for every ordinary ride. `trip` and
                        # `seg` are then the LAST leg's, so aboard and staying-on keep their meaning.


def final_stop(legs):
    """Where a router itinerary actually ends.

    Rides and walks do not agree on where the destination sits in the tuple: a ride is
    ('ride', trip, board, dep, alight, arr) and a walk is ('walk', from, to, t0, t1), so the destination is
    index 4 on one and index 2 on the other. Reading index 2 for both, which the first version of the
    end-of-route check did, silently asks whether the route BOARDED its last ride in the end state. The
    control finishes by riding to Hanover and walking over the Vermont line, so the two readings disagree
    there, which is exactly the case the check exists for.
    """
    for l in reversed(legs):
        if l[0] == 'ride': return int(l[4])
        if l[0] == 'walk': return int(l[2])
    return None


UNCAPPED = 10000   # --width at or above this is a proof run: every option is pushed
CEIL_CACHE_MAX = [4096]   # ceiling() rows kept per process; --jobs workers keep fewer
# --jobs: the node expansion runs in forked workers. The closure is parked here before the fork so a worker
# can call it without pickling it; IN_WORKER tells the quad test not to start builds of its own.
_EXPAND = [None]; IN_WORKER = [False]


def _worker_init(ceil_max):
    IN_WORKER[0] = True; CEIL_CACHE_MAX[0] = ceil_max


def _expand_job(args):
    return _EXPAND[0](*args)


def pack_states(states, n_words=4):
    """197 countries as four uint64 words, bit y in word y >> 6. The layout flight_menu.c reads."""
    col = np.zeros(n_words, np.uint64)
    for y in states:
        col[y >> 6] |= np.uint64(1) << np.uint64(y & 63)
    return col


_UNPACKED = {}


def unpack_states(words, n_states):
    """The set of bits in the four words. Cached by the words (Nov 29 2026): a search returns the same few thousand
    state sets millions of times, and the 197-step scan per candidate was 19% of a profiled flight repair."""
    key = tuple(int(w) for w in words)
    s = _UNPACKED.get(key)
    if s is None:
        out = []
        for i, w in enumerate(key):
            while w:
                low = w & -w
                y = i * 64 + low.bit_length() - 1
                if y < n_states: out.append(y)
                w ^= low
        s = _UNPACKED[key] = frozenset(out)
    return s


def load_flight_menu():
    """Compile flight_menu.c if the source is newer than the shared library, and return the CDLL.

    None means the compiler or the source is missing: the caller keeps the Python menu."""
    import ctypes, hashlib, subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, 'flight_menu.c')
    try:
        raw = open(src, 'rb').read()
    except OSError as e:
        print(f'  flight_menu.c unavailable ({e}); using the Python menu', flush=True)
        return None
    so = os.path.join(here, f'flight_menu_{hashlib.sha1(raw).hexdigest()[:10]}.so')
    try:
        if not os.path.exists(so):
            cmd = (['clang', '-O3', '-shared', src, '-o', so, '-fuse-ld=lld', '-Wl,/EXPORT:flight_menu_top']
                   if os.name == 'nt' else ['cc', '-O3', '-shared', '-fPIC', src, '-o', so])
            subprocess.run(cmd, check=True)
        lib = ctypes.CDLL(so)
    except Exception as e:
        print(f'  flight_menu.c unavailable ({e}); using the Python menu', flush=True)
        return None
    Dp = ctypes.POINTER(ctypes.c_double); Ip = ctypes.POINTER(ctypes.c_int)
    Bp = ctypes.POINTER(ctypes.c_ubyte); U64p = ctypes.POINTER(ctypes.c_uint64)
    LLp = ctypes.POINTER(ctypes.c_longlong)
    lib.flight_menu_top.restype = ctypes.c_int
    lib.flight_menu_top.argtypes = [
        ctypes.c_int, ctypes.c_double, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, U64p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        Ip, Ip, Dp, Ip, Ip, Ip, Ip, Ip, Dp, Dp, Ip, Bp, Ip, Ip, Ip, Dp, Ip, Ip, Dp, Dp, Dp, Dp,
        ctypes.c_double, ctypes.c_double, ctypes.c_double, ctypes.c_int,
        ctypes.c_int, Ip, Ip, ctypes.c_int, Ip, Ip, ctypes.c_int,
        Ip, Dp, Ip, U64p, Ip, Ip, Ip, LLp]
    lib._ct = dict(Dp=Dp, Ip=Ip, Bp=Bp, U64p=U64p, LLp=LLp)
    return lib


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start'); ap.add_argument('--at')
    ap.add_argument('--end'); ap.add_argument('--by')
    ap.add_argument('--tz', default='America/New_York')
    ap.add_argument('--dir', default='forward', choices=('forward', 'backward'))
    ap.add_argument('--target', type=float, default=238.0, help='hours the route must come in under')
    ap.add_argument('--states', type=int, default=N_STATES, help='how many states to require (fewer = a test case)')
    ap.add_argument('--horizon', type=float, default=24, help='hours ahead to look for a departure')
    ap.add_argument('--hub', type=int, default=6, help='fallback alight rule when no deadline is given: the stop '
                    'has at least this many services. With --end/--by the deadline tables decide instead.')
    ap.add_argument('--order', default=None, choices=('rate', 'states', 'early', 'slack'),
                    help="which ride to try first: 'rate' hours per new state, 'states' most new states, "
                         "'early' earliest arrival, 'slack' how much room the move leaves against the "
                         "deadline tables. 'slack' is the default because it is measured better: 25 states "
                         "for 'rate', 28 for slack, 29 with --dedupe as well. It needs --end/--by and falls "
                         "back to 'rate' without them.")
    ap.add_argument('--split', default='on', choices=('on', 'off'), help='keep the collecting-before-'
                    'positioning split as the first sort key. It is on by default because that is what has '
                    'been measured, not because it has been justified: no positioning ride can outrank a '
                    'collecting one however much more slack it leaves, which is the second live item in '
                    'CLAUDE.md and the shape that buries Spokane to Pasco and Saint George. `off` ranks '
                    'purely by the mode\'s own key, and --track says which reproduces the control.')
    ap.add_argument('--goal', action='store_true', help='one forward scan per node, promoting the first ride of the fastest chain to each owed state. Answers forcedness rather than comfort, which is what every score tried so far measures and what the control keeps violating: at Conway it gives up 33 h of pair margin, at Pasco it takes +1.9 h with the whole East still owed. It adds no new kind of move, only re-ranks rides already on the menu, so nothing downstream of the leg tuple changes. Costs about 30 ms a node against a per-node budget of about 40.')
    ap.add_argument('--pairrank', action='store_true', help='with --track and --pairs: also report where the '
                    'pair margin would have ranked each control leg, over the whole option list. This is '
                    'the diagnostic --rerank cannot be: it prices every option, which only 40 nodes can '
                    'afford, and it answers whether the pair margin promotes the legs slack buries before '
                    'anything is optimised to do it in the inner loop.')
    ap.add_argument('--rerank', type=int, default=0, help='re-rank this many of the top options by the pair '
                    'margin before --width cuts. Needs --pairs. The slack key asks how close a move leaves '
                    'the chain to losing the single state it can least afford; this asks the same question '
                    'about pairs, which is what the deep chains actually lose on. 0 is off, and off is the '
                    'default until a replay says otherwise: a ranking change that reproduces fewer of the '
                    'control\'s legs is a worse ranking however good its reasoning sounds.')
    ap.add_argument('--width', type=int, default=12, help='rides tried per node')
    ap.add_argument('--board-stops', choices=('hub', 'useful', 'all'), default='useful',
                    help='--dir backward: where a city trip may be boarded. useful (the default) mirrors the forward '
                         'alight rule: an intercity stop or a footpath to one, a walk-in, a stop two city routes share, '
                         'or a stop in another state than where the ride ends. all boards at every stop, which at a '
                         'big city system is thousands of options a node and ran the Nov 6 gate out of memory. '
                         'hub (Nov 6, opt-in): a city trip is boarded at an intercity stop, a walk-in or over '
                         'a state line; at an interchange only as the second half of a two-ride city journey from '
                         'one of those (wait at most --city-horizon), joined into one move, so subway interchanges '
                         'never become nodes. Under useful, half the Nov 6 gate queue sat at 1565 New York stops '
                         'holding only 543 state sets: the same chain parked at ~400 stations. Measured, hub does not fix that: '
                         'in New York all 790 queued stops are hubs (347 served by Coach USA, ibus, Flix or Amtrak, the '
                         'rest a footpath from one), the NY share fell only 50%% -> 38%%, and nodes cost ~5x. Density, '
                         'not a boarding rule; the fix would be merging stops a footpath apart.')
    ap.add_argument('--city-stops', choices=('useful', 'all'), default='all',
                    help="where a city-transit ride may be left. 'all': at every stop it calls at, the old behaviour. "
                         "'useful' (Oct 19): only where getting off can matter: an intercity stop or one the router "
                         "links on foot to an intercity stop, a border walk-in point, a stop in another state than the "
                         "one boarded at, or an interchange (a second city route there or a footpath away). The NYC "
                         "subway made every station its own node, and the deepest layers of the X reproduction "
                         "filled with chains parked at Christopher St, 2 Av and 28 St owing the same 15 states.")
    ap.add_argument('--menu', choices=('c', 'py', 'check'), default='c',
                    help="how best_first builds a node's menu. 'c' (menu.c) generates the candidates and keeps only "
                         "the top --width, which is all best_first uses: profiled Oct 12, a node offered ~59000 "
                         "candidates for 12 used and building/sorting them was ~85%% of the run. 'py' is the "
                         "original rides_from + sort_opts. 'check' runs both on every node and stops on the first "
                         "difference. The bus library needs --order slack, --end/--by and at most 64 states. The flight "
                         "library (flight_menu.c) needs --order states and --end/--by, and does not cover --city-hop. "
                         "Both need no --dedupe and no --pairs re-rank; anything else uses 'py'.")
    ap.add_argument('--mode', default='best', choices=('best', 'dfs'),
                    help="'best' expands the most promising node anywhere in the frontier; 'dfs' dives and "
                         "backtracks, which cannot recover from a bad first guess inside ten minutes")
    ap.add_argument('--queue', type=int, default=200000, help='frontier cap for --mode best')
    ap.add_argument('--frontier', choices=('credit', 'slack', 'depth'), default='credit',
                    help="how best_first orders its frontier. 'credit': hours spent minus --credit per state collected "
                         "(the measured default). 'slack': the same, minus --slack-weight times the node's room before "
                         "the most urgent owed state closes (min over owed y of L[y][stop], and L_end, minus the clock). "
                         "Credit rewards collecting cheap states early, which buries routes that carry the Plains to "
                         "the end the way X does (Oct 12: every deep chain sat in the Midwest owing the whole West). "
                         "Judge it with --xprobe, not by eye.")
    ap.add_argument('--slack-weight', type=float, default=1.0)
    ap.add_argument('--key', choices=('slack', 'pair'), default='slack',
                    help="the room term in --frontier slack/depth. 'slack': min over owed y of L[y][stop] minus the "
                         "clock, one state at a time. 'pair': the pair margin, the latest you can be here and still "
                         "collect the tightest pair of owed states in either order (needs --pairs). Measured Oct 19 "
                         "over one X-reproduction frontier: X's middle (Newton, OKC, Houston) had 717-2337 ahead "
                         "under slack and 0-2 under pair, because a Midwest-first chain owing CA and WA from Chicago "
                         "has single-state room to spare and no room for the pair.")
    ap.add_argument('--xprobe', help="route pickle (e.g. ../out/res_x.pkl): at exit, rank that route's own prefix "
                                     "nodes against the final frontier under this run's ordering")
    ap.add_argument('--credit', type=float, default=5.0, help='hours a collected state is worth when ordering '
                    'the frontier. Ranking by state count alone plateaus: every node at 23 states has to be '
                    'expanded before any at 22, and there are combinatorially many. The reference route '
                    'averages 237/48 = 4.94 h per state, so crediting about that much turns the priority into '
                    'hours per state, which is the thing being minimised.')
    ap.add_argument('--span', type=float, default=260, help='hours the deadline tables scan back over')
    ap.add_argument('--budget', type=float, default=900); ap.add_argument('--nodes', type=int, default=2000000)
    ap.add_argument('--extend', type=float, default=0, help='hours a run may run past --budget while its frontier '
                    'keeps falling (checked once per --extend-step); 0 = stop at --budget')
    ap.add_argument('--extend-step', type=float, default=1800, help='seconds per extension, and the window over '
                    'which the frontier must have fallen')
    ap.add_argument('--save-queue', help='best-first: write the frontier and run state here every --checkpoint '
                    'seconds and when the run stops with nodes still queued, so --resume-queue can carry on')
    ap.add_argument('--checkpoint', type=float, default=3600, help='seconds between --save-queue writes')
    ap.add_argument('--jobs', type=int, default=1, help='best-first: expand nodes in this many forked workers '
                    '(Linux/WSL only). Main pops a batch, workers build menus and run the table tests, main does '
                    'dominance and the queue. Changes expansion order, not what is pruned')
    ap.add_argument('--batch', type=int, default=16, help='--jobs: nodes popped per worker per round')
    ap.add_argument('--resume-queue', help='best-first: start from a --save-queue file instead of the start stop. '
                    'The search flags and the pair key must match the run that wrote it')
    ap.add_argument('--track', help='reference route pickle: replay its rides through this search and report, '
                    'leg by leg, whether the menu offers them and where they rank. 237 is a control: the test '
                    'is that it reproduces, not that it is beaten.')
    ap.add_argument('--foot-dom', action='store_true',
                    help='--dir backward (Nov 7): also drop a popped node when a node already expanded at a footpath '
                         'neighbour holds a superset of its states and is later by the walk plus MIN_TRANSFER, and '
                         'every stop the first looks at on foot the second also looks at no earlier. Then every ride '
                         'that could reach the first reaches the second in time, so nothing is lost, and if the second '
                         'is dead under a bound so is the first. 39%% of the Nov 6 gate queue was such a copy (one '
                         'station under two stop ids, Penn Station vs Port Authority). A node next to a border '
                         'walk-in point whose state it does not hold is never dropped this way.')
    ap.add_argument('--front-dom', choices=('off', 'push', 'all'), default='off',
                    help="best-first (Nov 10): apply the pop-side dominance test (an expanded node at the same stop "
                         "with a superset of the states, there no later; _beats) to nodes before they sit in the "
                         "frontier. 'push': a child is not queued when a node with the same states was already "
                         "expanded at that stop MIN_TRANSFER earlier (one lookup). It would die at pop anyway, so no "
                         "route is lost; only the frontier is smaller (the order of expansion can shift, since a "
                         "rejected pop used to take a layer's turn). 'all': also not queued when such a twin is "
                         "already QUEUED, and a sweep, each time the frontier doubles and at --queue, drops queued "
                         "nodes an expanded node beats (superset of the states) and queued nodes another queued node "
                         "at the same stop beats (the survivor stays queued, so nothing the dropped node could do is "
                         "lost). Measured on a full "
                         "2,000,819-node frontier (Dakar -> Warsaw, 26 owed): 63.2%% beaten by an expanded node, "
                         "22.3%% more by a queued one, 14.5%% left.")
    ap.add_argument('--dedupe', action='store_true', help='drop options another option can already do '
                    'everything of, which is most of them: the control\'s forty legs hold 3868010 options '
                    'and 71693 survivors. Still opt-in, because making it the default changes what every '
                    'search sees and that deserves its own measurement, not a coat-tail ride on this one.')
    ap.add_argument('--pairs-owed', action='store_true', help='build the pair table only for the states not in '
                    '--have: a segment search owing 15 of 197 countries needs 210 reverse scans, not 38612 '
                    '(hfcyttec, Nov 10). Pairs touching a held state are left unknown and never prune. In memory, '
                    'not cached. Without it the table is the full one, as before.')
    ap.add_argument('--pairs', default=None, choices=('report', 'pop', 'push'), help='kill a node when two states it '
                    'still owes cannot both be collected, in either order, and still finish. The per-state '
                    'test L[y][stop] >= t is what the search already has, and the run-1 chain passed it at '
                    'every leg while being dead from Springfield MA onward. The pair test is the same scans '
                    'seeded one step deeper and is just as exact. `pop` tests a node when it comes off the '
                    'frontier, `push` tests it before it goes on; which is cheaper is a measurement, not a '
                    'guess, so both exist. `report` builds the table and prunes nothing, which is the '
                    'baseline arm: the exit census then says how many of the deep bucket were jointly dead '
                    'all along, measured on a run the prune did not touch. Without it the baseline and the '
                    'pruned runs are not read with the same instrument. Needs --end and --by, like the '
                    'per-state tables.')
    ap.add_argument('--anatomy', action='store_true', help='with --track, break down each leg\'s option '
                    'list: how many options, how many distinct destinations, and how many survive exact '
                    'dominance. Answers whether a node with a million options has a million choices.')
    ap.add_argument('--city-hop', action='store_true',
                    help="offer city transit as one move: a small timetable scan over city feeds only, from the node, "
                    "to every intercity stop (or one a footpath away), border walk-in point, and first stop in "
                    "another state, carrying its real legs. Single city rides leave the menu. What the modelled "
                    "local hop was, with timetables instead of the taxi estimate (Oct 19: X's 23 legs outside the "
                    "width were mostly city legs once hops went off). Python menu only for now (--menu py).")
    ap.add_argument('--depth-bias', type=float, default=0.0,
                    help="--frontier depth: extra pops per turn for deeper layers (deepest gets 1 + this, the "
                    "shallowest 1). 0 is plain round-robin.")
    ap.add_argument('--split-at', help="forward, meet in the middle (Oct 30): a popped node whose clock has reached "
                    "this time (same --tz) is not expanded but written to --harvest as a label (stop, time, states "
                    "held). Every pruning test still runs first, so with the menu uncapped and the queue emptied the "
                    "harvest is every head that can still finish. The join with a backward half is mitm_join.py.")
    ap.add_argument('--harvest', help='with --split-at: pickle of the labels, default <--out>.harvest')
    ap.add_argument('--tour', type=float, default=0.0,
                    help="weight of the tour shortfall (Oct 30, tour_est.py): at pop, a node's riding-only tour "
                         "through every owed state into the end state, minus its time to the deadline. A node that "
                         "cannot finish on riding alone goes back into the frontier this many times its shortfall "
                         "later. Only ever adds, so scoring at pop is exact (A*'s lazy re-key). Ranks, never prunes: "
                         "the tour is a beam, an overestimate of the riding floor. Needs --end and --by. 0 = off.")
    ap.add_argument('--tour-width', type=int, default=20, help='--tour: beam width (3 was noisy, +15 h vs 20)')
    ap.add_argument('--hop-slots', type=int, default=0, help='--city-hop: also keep the best this many hops ranked '
                    'below --width, so city positioning is never cut entirely (Chicago to O''Hare for the Kenosha bus '
                    'is 625 of 780 under --goal)')
    ap.add_argument('--city-horizon', type=float, default=4.0, help='hours a --city-hop journey may take')
    ap.add_argument('--city-rounds', type=int, default=4, help='city rides a --city-hop journey may chain')
    ap.add_argument('--groups', default=None, metavar='FILE',
                    help='hinge groups (JSON lists of state names): with --key pair, the margin and the key also take '
                         'the tightest owed group as a whole (group_tables.py), so a chain that leaves a region of '
                         'sparse services before clearing it dies, or ranks low, although every pair of it is in reach')
    ap.add_argument('--burn', type=float, default=0, metavar='W',
                    help='with --groups: rank a move down by W x the hinge slack it burns beyond its travel time (the '
                         'drop in the tightest owed group\'s latest-clearing time from here to there). Deadline-'
                         'independent, so it sees a region left early even when every margin is still large. Ranking '
                         'only: the prune stays on the exact margins.')
    ap.add_argument('--owed-cost', type=float, default=0, metavar='W',
                    help='--frontier slack/depth: add W x the summed expected wait to get into every owed state '
                         '(owed_wait.py, from the router own connections) to the priority of a node. Inside a layer '
                         'every chain has the same state count, so without it a chain that skipped the weekly-flight '
                         'states always looks cheaper than one that cleared them (46 d run, Nov 7: the search left '
                         'Fiji for Asia at its second move). Ranking only, never prunes.')
    ap.add_argument('--triples', choices=('off', 'push'), default='off',
                    help="exact triple bound at push, after the pair test (pair_tables.TripleTables). Needs --pairs.")
    ap.add_argument('--triple-gate', type=float, default=24.0,
                    help="hours: only test nodes whose pair margin is under this. A cost gate, not a correctness "
                    "rule: the bound is exact, so where it runs cannot prune a live chain")
    ap.add_argument('--triple-tries', type=int, default=3, help="triples tested per node")
    ap.add_argument('--quads', choices=('off', 'push'), default='off',
                    help="exact quad bound at push, after the triple test (pair_tables.QuadTables). Needs --triples "
                    "and the complete triple table (build_triples.py)")
    ap.add_argument('--quad-gate', type=float, default=24.0, help="hours: only test nodes whose pair margin is "
                    "under this (a cost gate, as --triple-gate)")
    ap.add_argument('--quad-k', type=int, default=4, help="tightest owed triples a node extends to quads "
                    "(quad_probe.py measured 4)")
    ap.add_argument('--quad-workers', type=int, default=4, help="processes building new quads off the hot path "
                    "(each holds a router, ~8 GB)")
    ap.add_argument('--pair-k', type=int, default=1, help="with --key pair: rank by the mean of the k tightest owed "
                    "pair margins instead of the tightest alone (1). Ranking only; the prune is still the tightest.")
    ap.add_argument('--days', type=int, default=20); ap.add_argument('--out')
    ap.add_argument('--resume-at', help='start the search at --start at this time (same --tz), with --have already '
                    'collected; the clock still runs from --at, so a mid-route node of a known route can be '
                    'searched on its own (diagnostic)')
    ap.add_argument('--have', help='comma-separated state abbreviations already collected at --resume-at')
    ap.add_argument('--skip', help='backward only: comma-separated states the chain does not owe (held as collected '
                    'from the end), for a front that hands over to a known tail, e.g. WY,UT,ID,OR,WA,MT')
    ap.add_argument('--end-stop', help='backward only: seed at the stops of --end with exactly this name (else those '
                    'containing it), not at every stop of the state, for a front that must meet one departure')
    a = ap.parse_args()
    # Default order: 'slack' for buses (X's control is calibrated on it), 'states' for flights (BUS48_FLIGHTS=1):
    # replaying Nick's hand chains for HFCYTTEC segments 2-4 (hfcyttec/docs/ranking_analysis_nov8.md), 'states' put
    # the worst hand leg at rank 38 against 52 and never cost a leg more than two places.
    if a.order is None: a.order = 'states' if FLIGHTS else 'slack'
    if FLIGHTS and a.width < 40:
        print(f'  note: --width {a.width} is under 40; a hand-checked flight leg has ranked as low as 38 '
              '(hfcyttec/docs/ranking_analysis_nov8.md)', flush=True)
    back = a.dir == 'backward'
    if (a.skip or a.end_stop) and not back: sys.exit('--skip and --end-stop are backward only')
    when = datetime.fromisoformat(a.by if back else a.at).replace(tzinfo=ZoneInfo(a.tz))
    T0 = when.timestamp()
    if a.split_at and back: sys.exit('--split-at is forward only for now')
    SPLIT = datetime.fromisoformat(a.split_at).replace(tzinfo=ZoneInfo(a.tz)).timestamp() if a.split_at else None
    harvest = []
    # backward: the window ends a little after --by unless --at names its first day (then it is the forward router)
    router_args = ((when.date() if not back else datetime.fromisoformat(a.at).date() if a.at
                    else (when - __import__('datetime').timedelta(days=12)).date()), a.days)
    R = cached_router(*router_args)
    if FLIGHTS:
        ABBR.update({n_: n_ for n_ in R.state_names})       # ISO codes name themselves
        # every arrival of a trip at a stop (a set: a merged turnaround chain can visit a stop twice)
        _arr_at = defaultdict(set)
        for k_, key_ in enumerate(R.ctrip): _arr_at[(key_, int(R.cto[k_]))].add(float(R.arr[k_]))
    ab = lambda x: ABBR[R.state_names[x]] if x >= 0 else '--'
    owes = lambda got: ','.join(sorted(ABBR[n] for i, n in enumerate(R.state_names) if i not in got and n in ABBR))   # progress lines
    print(f'{a.dir} from {when:%a %Y-%m-%d %H:%M}, limit {a.target} h, {a.states} states required', flush=True)

    # connections grouped by trip, in order, so boarding a trip and riding on is one move
    t_build = time.time()
    trip_conns = defaultdict(list)
    for k in range(len(R.dep)): trip_conns[R.ctrip[k]].append(k)
    for v in trip_conns.values(): v.sort(key=lambda k: R.dep[k])
    # Where each connection sits in its own trip. Both directions need this to know where boarding or
    # alighting happens along a trip, and both were finding it by walking the trip's connection list from
    # the front for every candidate. On a long-distance train that is a few hundred comparisons, paid once
    # per arrival considered, per node; backward crawled at one node a second because of it. The position
    # never changes, so record it once here and the lookup becomes an array index.
    conn_pos = np.empty(len(R.dep), dtype=np.int32)
    for v in trip_conns.values():
        for n_, k_ in enumerate(v): conn_pos[k_] = n_
    board_at = defaultdict(list)          # stop -> connections departing it, by time
    for k in range(len(R.dep)): board_at[int(R.cfrom[k])].append(k)
    for v in board_at.values(): v.sort(key=lambda k: R.dep[k])
    dep_times = {s: [R.dep[k] for k in v] for s, v in board_at.items()}
    nserv = {s: len({R.trip_info.get(R.ctrip[k], ('', ''))[1] for k in v}) for s, v in board_at.items()}
    print(f'  indexed {len(R.dep)} connections over {len(trip_conns)} trips in {time.time() - t_build:.0f} s', flush=True)

    START = (int(a.start[1:]) if a.start and a.start.startswith('#') else      # '#N': router stop index
             R.stops_matching(a.start)[0] if a.start else None)
    inv = {v: k for k, v in ABBR.items()}
    if FLIGHTS: inv = {n_: n_ for n_ in R.state_names}   # ISO codes; some are also US abbreviations (IN, GA)

    # A state is collected by a ride OR by a border walk-in (Nick's rule 1 and 4). Counting only the states a
    # ride's stops sit in misses every state taken on foot, and the reference route takes Mississippi that way:
    # it rides to Holmes at Elvis Presley and walks 1.3 km to the line. Without this the search never collects
    # MS, MS stays owed for the rest of the route, and alight_ok then correctly refuses every stop east of
    # Texas because Mississippi can no longer be reached. time_router already built exactly these links, to the
    # virtual border points at and beyond first_virtual and to measured walk-link ends (R.walk_collects), so read them off rather than invent a rule.
    walkin = {}; walkin_to = {}       # walkin_to[(i, y)]: the far point of that walk-in, for a one-way finish
    for i in range(R.N):
        near = {}
        for j, w in R.foot.get(i, ()):
            if R.walk_collects(j):
                y = int(R.state[j])
                if y not in near or w < near[y]: near[y] = float(w); walkin_to[(i, y)] = int(j)
        if near: walkin[i] = tuple(sorted(near.items()))
    print(f'  {len(walkin)} stops can step over a state line on foot', flush=True)

    # Where a city-transit ride may be left (--city-stops useful). City transit is only ever a way between
    # intercity stops, or over a state line, so a stop on it matters only if one of those is reachable from it
    # without riding on: an intercity stop or a footpath to one, a border walk-in, or another city route to
    # change to. A stop in another state than the boarding stop is let through in rides_from/menu.c. These are
    # structural facts read off the router, not counts or radii: every footpath it built counts, however long.
    _city_feed = {fi for fi, f_ in enumerate(R.feeds) if getattr(f_, 'city', False)}
    _ct = R.ctrip
    city_trip_key = {key for key in trip_conns if key[0] in _city_feed}
    inter_stop = np.zeros(R.N, dtype=bool); city_routes = defaultdict(set)
    for k in range(len(R.dep)):
        key = _ct[k]; a_, b_ = int(R.cfrom[k]), int(R.cto[k])
        if key[0] in _city_feed:
            rt = R.trip_info.get((key[0], key[1]), ('', '', ''))[1]
            city_routes[a_].add((key[0], rt)); city_routes[b_].add((key[0], rt))
        else:
            inter_stop[a_] = inter_stop[b_] = True
    useful_stop = np.zeros(R.N, dtype=bool)
    hop_target = np.zeros(R.N, dtype=bool)   # --city-hop ends: an intercity stop or a footpath to one, a walk-in
    for s_ in range(R.N):
        nb = [s_] + [j for j, _ in R.foot.get(s_, ())]
        if any(inter_stop[j] for j in nb) or s_ in walkin:
            useful_stop[s_] = True; hop_target[s_] = True; continue
        rts = set()
        for j in nb: rts |= city_routes.get(j, set())
        if len(rts) >= 2: useful_stop[s_] = True
    board_l = useful_stop.tolist() if a.board_stops == 'useful' else [True] * R.N   # before --city-stops all
    if a.city_stops == 'all': useful_stop[:] = True
    useful_l = useful_stop.tolist(); hop_target_l = hop_target.tolist()
    if a.city_hop:
        if back or a.mode != 'best': sys.exit('--city-hop is forward best-first only')
        if a.dedupe: sys.exit('--city-hop does not go through Menu (--dedupe) yet')
    _route_of = {}; _endl_cache = []; cs_checked = [0]; CM = None

    def _endl_list():
        if not _endl_cache: _endl_cache.append(L_end.tolist())
        return _endl_cache[0]

    def route_of(key):
        r_ = _route_of.get(key)
        if r_ is None: r_ = _route_of[key] = R.trip_info.get((key[0], key[1]), ('', ''))[1]
        return r_
    _cs_cache = {}

    def city_scan(s, t, aboard):
        """Earliest arrival over city transit only, from (s, t), within --city-horizon and --city-rounds rides.
        Rounds as in RAPTOR: each one boards from the stops the last one improved, or their footpaths, so a
        journey is at most --city-rounds rides. Only the first departure per (route, next stop) is boarded at a
        stop: a later trip of the same route out the same way cannot arrive anywhere sooner. Returns (best,
        pred), pred[v] = (boarding conn, alighting conn, stop boarded from)."""
        ck = (s, t, aboard if aboard in city_trip_key else None)
        hit = _cs_cache.get(ck)
        if hit is not None: return hit
        cs = CM.get('cs') if CM is not None else None
        if cs is not None:
            res = cs(s, t, aboard)
            if a.menu == 'check':
                ref = _city_scan_reduce(s, *_city_scan_py(s, t, aboard))
                if res != ref or list(res[0]) != list(ref[0]):
                    print(f'city_scan C/Python mismatch at stop {s} t {t}', flush=True); sys.exit(4)
                cs_checked[0] += 1
            if len(_cs_cache) > 200000: _cs_cache.clear()
            _cs_cache[ck] = res
            return res
        res = _city_scan_py(s, t, aboard)
        if len(_cs_cache) > 200000: _cs_cache.clear()
        _cs_cache[ck] = res
        return res

    def _city_scan_reduce(s, best, pred):
        """Python's full scan cut down as menu.c's city_scan returns it: the useful ends in scan order, then the
        chains behind them. Only for --menu check."""
        ends = [v for v in best if v != s and v in pred and (hop_target_l[v] or (
            R.state[v] >= 0 and R.state[v] != R.state[s] and R.state[int(R.cfrom[pred[v][1]])] != R.state[v]))]
        b2 = {v: best[v] for v in ends}; p2 = {}
        for v in ends:
            x = v
            while x != s and x not in p2:
                p2[x] = pred[x]
                if x not in b2: b2[x] = best[x]
                x = pred[x][2]
        b2[s] = best[s]
        return b2, p2

    def _city_scan_py(s, t, aboard):
        H = t + a.city_horizon * 3600
        best = {s: t}; pred = {}; marked = [s]
        for rnd in range(a.city_rounds):
            nxt = []
            for u in marked:
                tu = best[u]
                for j, w in [(u, 0)] + list(R.foot.get(u, ())):
                    t_ok = tu + w
                    times = dep_times.get(j)
                    if not times: continue
                    i = bisect.bisect_left(times, t_ok); bl = board_at[j]; seen_r = set()
                    while i < len(times) and times[i] <= H:
                        k = bl[i]; i += 1
                        key = R.ctrip[k]
                        if key not in city_trip_key: continue
                        if not (rnd == 0 and key == aboard and j == s) and R.dep[k] < t_ok + MIN_TRANSFER: continue
                        rk = (key[0], route_of(key), int(R.cto[k]))
                        if rk in seen_r: continue
                        seen_r.add(rk)
                        for kk in trip_conns[key][int(conn_pos[k]):]:
                            at = float(R.arr[kk])
                            if at > H: break
                            to = int(R.cto[kk])
                            if at < best.get(to, np.inf):
                                best[to] = at; pred[to] = (k, kk, u); nxt.append(to)
            if not nxt: break
            marked = list(dict.fromkeys(nxt))
        return best, pred

    def city_hops(s, t, aboard, collected, cap, capl, endl, push):
        """One option per useful end of a city journey from (s, t): the moves --city-hop puts on the menu in
        place of the single city rides. The deadline tests are the ride loop's, applied at the end."""
        best, pred = city_scan(s, t, aboard)
        for v, at in best.items():
            if v == s or v not in pred: continue
            k_last, kk_last, _u = pred[v]
            cross = R.state[v] >= 0 and R.state[v] != R.state[s] and R.state[int(R.cfrom[kk_last])] != R.state[v]
            if not (hop_target_l[v] or cross): continue
            legs = []; got = set(); x = v
            while x in pred and x != s:
                k, kk, u = pred[x]
                key = R.ctrip[k]; cs = trip_conns[key]
                for c_ in cs[int(conn_pos[k]):int(conn_pos[kk]) + 1]:
                    st_ = int(R.state[int(R.cto[c_])])
                    if st_ >= 0: got.add(st_)
                legs.append((key, u, x, best[u], float(R.arr[kk]), None, (k, kk)))
                x = u
            if x != s: continue
            legs.reverse()
            key = legs[-1][0]
            fresh = any(y not in collected for y in got)
            if cap is not None:
                if not fresh:
                    if at > capl[v]: continue
                else:
                    if at > capl[v] and any(at > L[y][v] for y in range(N_STATES)
                                            if y not in collected and y not in got): continue
                    if at > endl[v]: continue
            elif not alight_ok(v, at, [y for y in range(N_STATES) if y not in collected and y not in got]):
                continue
            push(v, at, key, got, None, legs[-1][6], tuple(legs))
            for y, w in walkin.get(v, ()):
                if y in got or y in collected: continue
                at2 = at + 2 * w
                if cap is not None and (at2 > endl[v] or at > L[y][v]): continue
                if cap is not None and at2 > capl[v] and any(
                        at2 > L[z][v] for z in range(N_STATES) if z not in collected and z not in got and z != y):
                    continue
                lg = legs[:-1] + [legs[-1][:4] + (at2, y) + legs[-1][6:]]   # leg time includes the walk, as rides do
                push(v, at2, key, got | {y}, y, legs[-1][6], tuple(lg))
    city_stops_only = int(sum(1 for s_ in city_routes if not useful_stop[s_]))
    print(f'  city transit: {len(city_trip_key)} trips; {city_stops_only} of {len(city_routes)} city stops are '
          f'pass-through only (--city-stops {a.city_stops})', flush=True)

    # Both clocks on the same node. Going forward the search knows how long it has been out; these tables give
    # it the other half, how long it has left. One reverse scan from the end at its deadline gives the latest
    # you could be at each stop and still finish; seeding a second scan from a state's stops with those values
    # gives the latest you could be at each stop and still collect THAT state and then finish. So at any node,
    # if the clock is past L[y] for a state y still owed, that branch is already dead. That is a fact rather
    # than an estimate, and after the precompute it costs one array lookup.
    L = None; L_end = None; END_ST = None
    if a.end and a.by:
        END_ST = R.state_names.index(inv[a.end])
        D = datetime.fromisoformat(a.by).replace(tzinfo=ZoneInfo(a.tz)).timestamp()
        F = B.RevFast(R)
        st_stops = {x: [i for i in range(R.N) if R.state[i] == x] for x in range(N_STATES)}
        st_arr = {x: np.array(v, dtype=np.int64) for x, v in st_stops.items() if v}
        t_pre = time.time()

        def latest_from(nxt):
            # guard=False on purpose. The guard blocks a walk that crosses a state line into the target's
            # stop, which is a rule about how a search layer may collect a state, not about what is
            # physically possible. These tables are a feasibility bound: being too permissive only means a
            # dead branch survives a little longer, but being too strict prunes the answer. With the guard on
            # it refused the Hanover to Vermont line walk the route ends on, which put L_end[Hanover] one
            # minute before the route's own arrival there, and that one minute compounded backwards into four
            # hours by Houston and made Maine look uncollectable from Texas onwards.
            lat, ok, k0, k1 = F.layer(nxt, False, D - a.span * 3600, None)
            eff, _ = F.through(ok, k0, k1, np.ones(R.N, bool))
            return np.maximum(lat, eff)

        L_end = latest_from({int(s): D for s in st_stops[END_ST]})
        L = np.full((N_STATES, R.N), -np.inf)
        for y in range(N_STATES):
            nxt = {int(s): float(L_end[s]) for s in st_stops[y] if L_end[s] > -np.inf}
            if nxt: L[y] = latest_from(nxt)
        ls = L_end[START] if START is not None else -np.inf
        print('  deadline tables built in %.0f s; latest start that still finishes: %s'
              % (time.time() - t_pre, R.fmt_time(float(ls), START) if ls > -np.inf else 'unreachable'), flush=True)

    # One step deeper than L. L asks whether each owed state is still collectable on its own; the pair table
    # asks whether each owed PAIR is collectable in one order or the other. Same reverse scans, seeded from
    # y's stops with L[z] instead of L_end, so nothing here is estimated either. It matters because the
    # per-state test is structurally unable to see a chain that owes CA and WA from Springfield MA: each is
    # individually reachable, neither after the other.
    PT = None; Lm = None
    if a.key == 'pair' and not a.pairs: sys.exit('--key pair needs --pairs (push, so the margin doubles as the prune)')
    if a.pairs:
        if L is None:
            sys.exit('--pairs needs the deadline tables, which need --end and --by')
        from pair_tables import PairTables
        if back:
            # The mirror (rev_tables.py): earliest you can be at a stop having collected a set, starting anywhere at
            # or after T_min. Negated, so the same classes and the same `t > table` test work with -t.
            from rev_tables import FwdNeg, single_tables
            T_min_ = D - a.target * 3600
            Fm = FwdNeg(R, D)
            t_m = time.time(); Lm_end, Lm = single_tables(R, Fm, T_min_, st_stops)
            print(f'  mirror single-state tables in {time.time() - t_m:.0f} s (start floor '
                  f'{datetime.fromtimestamp(T_min_, ZoneInfo(a.tz)):%a %Y-%m-%d %H:%M})', flush=True)
            PT = PairTables(R, -T_min_, a.span, L_end=Lm_end, L=Lm, router_args=router_args, F=Fm)
        else:
            only_ = None
            if a.pairs_owed:
                # everything not in --have can still be owed (the start and end states too: harmless extra rows)
                have_ = {R.state_names.index(inv[x_.strip()]) for x_ in (a.have or '').split(',') if x_.strip()}
                only_ = [y_ for y_ in range(N_STATES) if y_ not in have_]
                print(f'  pair tables for the {len(only_)} states not in --have (--pairs-owed)', flush=True)
            PT = PairTables(R, D, a.span, L_end=L_end, L=L, router_args=router_args, only=only_)
    pair_kills = [0]; triple_kills = [0]; quad_kills = [0]
    pair_by = defaultdict(int); pair_at = defaultdict(int)   # stuck report (Nov 18 2026): which pair killed, where
    TE = None; tour_scored = set(); tour_moved = [0]
    if a.tour > 0:
        if L is None: sys.exit('--tour needs the deadline: --end and --by')
        from tour_est import TourEst
        t_te = time.time(); TE = TourEst(R, END_ST, width=a.tour_width)
        print(f'  tour estimate (width {a.tour_width}, weight {a.tour}) ready in {time.time() - t_te:.0f} s', flush=True)
    GT = None
    if a.groups:
        if PT is None or a.key != 'pair': sys.exit('--groups needs --key pair (it is combined with the pair margin)')
        import json as _json
        from group_tables import GroupTables
        _ix = {n_: i_ for i_, n_ in enumerate(R.state_names)}
        _gs = [[_ix[n_] for n_ in g_ if n_ in _ix] for g_ in _json.load(open(a.groups))]
        GT = GroupTables(PT, L, _gs, router_args=router_args)
        print(f'  hinge groups: {len(GT.groups)} ({sum(map(len, GT.groups))} states) from {a.groups}', flush=True)
    OW = None
    if a.owed_cost:
        from owed_wait import owed_wait
        OW = owed_wait(R, N_STATES) * 3600.0          # seconds, like spent
        OW_TOT = float(OW.sum())
        _top = sorted(range(N_STATES), key=lambda i_: -OW[i_])[:8]
        print(f'  owed-cost weight {a.owed_cost}: hardest ways in ' +
              ', '.join(f'{R.state_names[i_]} {OW[i_] / 3600:.0f} h' for i_ in _top), flush=True)
    TT = None
    if a.triples != 'off':
        if PT is None or a.key != 'pair' or a.pairs != 'push':
            sys.exit('--triples needs --key pair --pairs push (it is tested where the pair margin is computed)')
        from pair_tables import TripleTables
        TT = TripleTables(PT, tries=a.triple_tries)
    QT = None
    if a.quads != 'off':
        if TT is None: sys.exit('--quads needs --triples push')
        from pair_tables import QuadTables
        QT = QuadTables(TT, router_args, k=a.quad_k, workers=a.quad_workers)

    # menu.c: the same menu as rides_from + sort_opts, top --width only. Flat arrays built once, here, from the
    # same board_at / trip_conns / conn_pos / walkin the Python path reads, so both see one index.
    CM = None
    if (a.menu != 'py' and L is not None and a.order == 'slack' and not a.dedupe
            and not (PT is not None and a.rerank) and N_STATES <= 64 and not FLIGHTS):
        import ctypes, subprocess
        here = os.path.dirname(os.path.abspath(__file__)); src = os.path.join(here, 'menu.c')
        # named by the source's hash: Windows cannot overwrite a DLL another running search has loaded
        import hashlib
        so = os.path.join(here, f'menu_{hashlib.sha1(open(src, "rb").read()).hexdigest()[:10]}.so')
        try:
            if not os.path.exists(so):
                cmd = (['clang', '-O3', '-shared', src, '-o', so, '-fuse-ld=lld', '-Wl,/EXPORT:menu_top', '-Wl,/EXPORT:city_scan']
                       if os.name == 'nt' else ['cc', '-O3', '-shared', '-fPIC', src, '-o', so])
                subprocess.run(cmd, check=True)
            lib = ctypes.CDLL(so)
        except Exception as e:
            lib = None; print(f'  menu.c unavailable ({e}); using the Python menu', flush=True)
        if lib is not None:
            tid = R.trip_ids                      # trip key -> index, the same numbering csa.c uses
            tkey = [None] * len(tid)
            for kk_, ii_ in tid.items(): tkey[ii_] = kk_
            ct_ = np.ascontiguousarray(R._fa['ctrip'], dtype=np.int32)
            bptr = np.zeros(R.N + 1, dtype=np.int32); bl = []
            for s_ in range(R.N):
                bl.extend(board_at.get(s_, ())); bptr[s_ + 1] = len(bl)
            bconn = np.array(bl, dtype=np.int32); bdep = np.ascontiguousarray(np.asarray(R.dep, dtype=np.float64)[bconn])
            tptr = np.zeros(len(tid) + 1, dtype=np.int32); tl = []
            for ii_ in range(len(tid)):
                tl.extend(trip_conns.get(tkey[ii_], ())); tptr[ii_ + 1] = len(tl)
            tconn = np.array(tl, dtype=np.int32)
            wptr = np.zeros(R.N + 1, dtype=np.int32); wyl = []; wwl = []
            for s_ in range(R.N):
                for y_, w_ in walkin.get(s_, ()): wyl.append(y_); wwl.append(w_)
                wptr[s_ + 1] = len(wyl)
            CMa = dict(bptr=bptr, bconn=bconn, bdep=bdep, tptr=tptr, tconn=tconn,
                       conn_pos=np.ascontiguousarray(conn_pos, dtype=np.int32), ctrip=ct_,
                       cto=np.ascontiguousarray(R._fa['cto'], dtype=np.int32), arr=R._fa['arr'], dep=R._fa['dep'],
                       state=np.ascontiguousarray(R.state, dtype=np.int32),
                       city_trip=np.array([1 if tkey[ii_] in city_trip_key else 0 for ii_ in range(len(tid))], dtype=np.uint8),
                       useful=np.ascontiguousarray(useful_stop, dtype=np.uint8),
                       fptr=R._fa['ptr'], fto=R._fa['to'], fw=R._fa['w'],
                       wptr=wptr, wy=np.array(wyl, dtype=np.int32), ww=np.array(wwl, dtype=np.float64),
                       L=np.ascontiguousarray(L, dtype=np.float64), L_end=np.ascontiguousarray(L_end, dtype=np.float64))
            Dp = ctypes.POINTER(ctypes.c_double); Ip = ctypes.POINTER(ctypes.c_int); Bp = ctypes.POINTER(ctypes.c_ubyte)
            Up = ctypes.POINTER(ctypes.c_uint64); LLp = ctypes.POINTER(ctypes.c_longlong)
            lib.menu_top.restype = ctypes.c_int
            lib.menu_top.argtypes = ([ctypes.c_int, ctypes.c_double, ctypes.c_int, ctypes.c_uint64,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int]
                                     + [Ip, Ip, Dp, Ip, Ip, Ip, Ip, Ip, Dp, Dp, Ip, Bp, Bp, ctypes.c_int, Ip, Ip, Dp, Ip, Ip, Dp, Dp, Dp, Dp]
                                     + [ctypes.c_double, ctypes.c_double, ctypes.c_int, ctypes.c_int, Ip, Ip,
                                        ctypes.c_int, Ip, ctypes.c_int]
                                     + [Ip, Dp, Ip, Up, Ip, Ip, Ip, LLp])
            ptr_ = lambda v: v.ctypes.data_as(Dp if v.dtype == np.float64 else Bp if v.dtype == np.uint8 else Ip)
            CMp = {k_: ptr_(v) for k_, v in CMa.items()}
            W_ = max(1, a.width)
            CMo = dict(to=np.zeros(W_, np.int32), at=np.zeros(W_), trip=np.zeros(W_, np.int32),
                       got=np.zeros(W_, np.uint64), walk=np.zeros(W_, np.int32), k=np.zeros(W_, np.int32),
                       kk=np.zeros(W_, np.int32), total=np.zeros(1, np.int64))
            seen_stamp = np.zeros(len(tid), np.int32); stamp_ = [0]
            CM = dict(lib=lib, a=CMa, p=CMp, o=CMo, tid=tid, tkey=tkey, seen=seen_stamp, stamp=stamp_, W=W_,
                      Up=Up, LLp=LLp, Ip=Ip, Dp=Dp, total=[0])
            if a.city_hop:
                # --city-hop's per-node scan in C (menu.c city_scan); Python keeps the hop assembly
                rmap = {}
                rid = np.array([rmap.setdefault((tkey[ii_][0], route_of(tkey[ii_])), len(rmap)) for ii_ in range(len(tid))],
                               dtype=np.int32)
                csa_ = dict(rid=rid, bstamp=np.full(R.N, -1, np.int32), best=np.zeros(R.N), pk=np.zeros(R.N, np.int32),
                            pkk=np.zeros(R.N, np.int32), pu=np.zeros(R.N, np.int32), touched=np.zeros(R.N + 1, np.int32),
                            marked=np.zeros(R.N + 1, np.int32), nxt=np.zeros(R.N + 1, np.int32),
                            mstamp=np.zeros(R.N, np.int32), hr=np.zeros(1 << 15, np.int32), hc=np.zeros(1 << 15, np.int32),
                            hstamp=np.zeros(1 << 15, np.int32), hgen=np.zeros(1, np.int32),
                            hop_target=np.ascontiguousarray(hop_target, dtype=np.uint8),
                            cfrom=np.ascontiguousarray(R._fa['cfrom'], dtype=np.int32),
                            ends=np.zeros(R.N + 1, np.int32), n_ends=np.zeros(1, np.int32))
                csp_ = {k_: ptr_(v) for k_, v in csa_.items()}
                lib.city_scan.restype = ctypes.c_int
                lib.city_scan.argtypes = ([ctypes.c_int, ctypes.c_double, ctypes.c_int, ctypes.c_double, ctypes.c_double, ctypes.c_int]
                                          + [Ip, Ip, Dp, Ip, Ip, Ip, Ip, Ip, Dp, Dp, Bp, Ip, Ip, Ip, Dp, ctypes.c_int]
                                          + [Ip, Dp, Ip, Ip, Ip, Ip, Ip, Ip, Ip, Ip, Ip, Ip, Ip]
                                          + [Bp, Ip, Ip, Ip, Ip])
                cs_gen = [0]; P_ = CMp

                def _cs(s, t, aboard):
                    cs_gen[0] += 1; g = cs_gen[0]
                    ab = tid.get(aboard, -1) if aboard in city_trip_key else -1
                    n_ = lib.city_scan(int(s), float(t), int(ab), float(t + a.city_horizon * 3600), float(MIN_TRANSFER),
                                       int(a.city_rounds), P_['bptr'], P_['bconn'], P_['bdep'], P_['tptr'], P_['tconn'],
                                       P_['conn_pos'], P_['ctrip'], P_['cto'], P_['arr'], P_['dep'], P_['city_trip'],
                                       csp_['rid'], P_['fptr'], P_['fto'], P_['fw'], g, csp_['bstamp'], csp_['best'],
                                       csp_['pk'], csp_['pkk'], csp_['pu'], csp_['touched'], csp_['marked'], csp_['nxt'],
                                       csp_['mstamp'], csp_['hr'], csp_['hc'], csp_['hstamp'], csp_['hgen'],
                                       csp_['hop_target'], csp_['cfrom'], P_['state'], csp_['ends'], csp_['n_ends'])
                    # only the useful ends (in scan order) and the chains behind them: the rest never leaves C
                    ends_ = csa_['ends'][:int(csa_['n_ends'][0])].tolist()
                    bv, pk_, pkk_, pu_ = csa_['best'], csa_['pk'], csa_['pkk'], csa_['pu']
                    best = {v: float(bv[v]) for v in ends_}; pred = {}
                    for v in ends_:
                        x = v
                        while x != s and x not in pred:
                            pred[x] = (int(pk_[x]), int(pkk_[x]), int(pu_[x]))
                            if x not in best: best[x] = float(bv[x])
                            x = pred[x][2]
                    best[s] = float(bv[s])
                    return best, pred
                CM['cs'] = _cs
            print(f'  menu.c: {len(bconn)} departures, {len(tid)} trips, {len(wyl)} walk-ins indexed', flush=True)

    # flight_menu.c: the flight rules do not fit menu.c (197 states, claim versus airside, one offer per drive
    # chain). Same flat index, states order. --menu check compares it with rides_from on every node.
    if (CM is None and FLIGHTS and a.menu != 'py' and L is not None and a.order == 'states' and not a.dedupe
            and not (PT is not None and a.rerank) and not a.city_hop and N_STATES <= 256):
        lib = load_flight_menu()
        if lib is not None:
            tid = R.trip_ids
            tkey = [None] * len(tid)
            for kk_, ii_ in tid.items(): tkey[ii_] = kk_
            n_trips = len(tid)
            is_dr = np.zeros(max(n_trips, 1), np.uint8)
            chain_of = np.full(max(n_trips, 1), -1, np.int32)
            chains = {}
            for key, ii_ in tid.items():
                if key not in R.is_drive: continue
                is_dr[ii_] = 1
                pref = key[1].split('|')[0] if isinstance(key, tuple) and isinstance(key[1], str) else key
                chain_of[ii_] = chains.setdefault(pref, len(chains))
            def _col(xs, dt):
                return np.ascontiguousarray(np.array(xs, dtype=dt) if len(xs) else np.zeros(1, dtype=dt))
            bptr = np.zeros(R.N + 1, np.int32); bl = []
            for s_ in range(R.N):
                bl.extend(board_at.get(s_, ())); bptr[s_ + 1] = len(bl)
            tptr = np.zeros(n_trips + 1, np.int32); tl = []
            for ii_ in range(n_trips):
                tl.extend(trip_conns.get(tkey[ii_], ())); tptr[ii_ + 1] = len(tl)
            fptr = np.zeros(R.N + 1, np.int32); fto_l, fw_l = [], []
            for s_ in range(R.N):
                for j_, w_ in R.foot.get(s_, ()): fto_l.append(int(j_)); fw_l.append(float(w_))
                fptr[s_ + 1] = len(fto_l)
            wptr = np.zeros(R.N + 1, np.int32); wyl, wwl = [], []
            for s_ in range(R.N):
                for y_, w_ in walkin.get(s_, ()): wyl.append(int(y_)); wwl.append(float(w_))
                wptr[s_ + 1] = len(wyl)
            bconn = _col(bl, np.int32)
            W_ = max(1, a.width)
            ct = lib._ct
            ptr_ = lambda v, kind: np.ascontiguousarray(v).ctypes.data_as(ct[kind])
            CM = dict(flight=True, lib=lib, tid=tid, tkey=tkey, stamp=[0], total=[0], W=W_, ct=ct,
                      seen=np.zeros(max(n_trips, 1), np.int32),
                      chain_seen=np.zeros(max(len(chains), 1), np.int32),
                      p=dict(bptr=bptr, bconn=bconn,
                             bdep=np.ascontiguousarray(R.dep[bconn] if bl else np.zeros(1), dtype=np.float64),
                             tptr=tptr, tconn=_col(tl, np.int32),
                             conn_pos=np.ascontiguousarray(conn_pos, dtype=np.int32),
                             ctrip=np.ascontiguousarray(R._fa['ctrip'], dtype=np.int32),
                             cto=np.ascontiguousarray(R._fa['cto'], dtype=np.int32),
                             arr=np.ascontiguousarray(R._fa['arr'], dtype=np.float64),
                             dep=np.ascontiguousarray(R._fa['dep'], dtype=np.float64),
                             state=np.ascontiguousarray(R.state, dtype=np.int32),
                             is_drive=is_dr, chain_of=chain_of, fptr=fptr, fto=_col(fto_l, np.int32),
                             fw=_col(fw_l, np.float64), wptr=wptr, wy=_col(wyl, np.int32), ww=_col(wwl, np.float64),
                             L=np.ascontiguousarray(L, dtype=np.float64),
                             L_end=np.ascontiguousarray(L_end, dtype=np.float64)),
                      o=dict(to=np.zeros(W_, np.int32), at=np.zeros(W_, np.float64), trip=np.zeros(W_, np.int32),
                             got=np.zeros(W_ * 4, np.uint64), walk=np.zeros(W_, np.int32),
                             k=np.zeros(W_, np.int32), kk=np.zeros(W_, np.int32), total=np.zeros(1, np.int64)))
            CM['pp'] = {k_: ptr_(v, 'Dp' if v.dtype == np.float64 else 'Bp' if v.dtype == np.uint8 else 'Ip')
                        for k_, v in CM['p'].items()}
            print(f'  flight_menu.c: {len(bl)} departures, {n_trips} trips, {len(chains)} drive chains', flush=True)

    if a.menu == 'check' and CM is None:
        sys.exit('--menu check: the C menu is not active (unavailable, or this mode is not one it covers: '
                 'buses need --order slack and at most 64 states; flights need --order states; both need '
                 '--end/--by, no --dedupe, no --pairs re-rank, and flights no --city-hop)')

    def _flight_menu(stop, t, aboard, collected, goal):
        """rides_from + sort_opts(--order states) for one flight node. Top --width only."""
        c_ = CM; o = c_['o']; pp = c_['pp']; ct = c_['ct']
        col = pack_states(collected)
        cap = np.ascontiguousarray(ceiling(collected), dtype=np.float64)
        gl = [g for g in (goal or ()) if g[0] != 'hop']
        gt = np.array([c_['tid'][g[0]] for g in gl], dtype=np.int32) if gl else np.zeros(1, np.int32)
        gs_ = np.array([int(g[1]) for g in gl], dtype=np.int32) if gl else np.zeros(1, np.int32)
        ab = c_['tid'].get(aboard, -2) if aboard is not None else -2
        landside = aboard is not None and (float(t) - CLAIM_EXTRA) in _arr_at.get((aboard, stop), ())
        ground = landside or aboard is None or aboard in R.is_drive
        sp = getattr(R, 'same_plane', None)
        sp_ok = (not landside) or (sp is not None and bool(sp[stop]))
        nxt = -1
        table = getattr(R, 'next_plane', None) or {}
        if aboard is not None and table:
            nk = table.get((aboard, stop))
            if nk is not None: nxt = c_['tid'].get(nk, -1)
        if c_['stamp'][0] > 2_000_000_000:
            c_['seen'][:] = 0; c_['chain_seen'][:] = 0; c_['stamp'][0] = 0
        n = c_['lib'].flight_menu_top(
            int(stop), float(t), int(ab), int(nxt), 1 if ground else 0, 1 if sp_ok else 0,
            col.ctypes.data_as(ct['U64p']), R.N, N_STATES, len(c_['tkey']),
            pp['bptr'], pp['bconn'], pp['bdep'], pp['tptr'], pp['tconn'], pp['conn_pos'], pp['ctrip'],
            pp['cto'], pp['arr'], pp['dep'], pp['state'], pp['is_drive'], pp['chain_of'],
            pp['fptr'], pp['fto'], pp['fw'], pp['wptr'], pp['wy'], pp['ww'], pp['L'], pp['L_end'],
            cap.ctypes.data_as(ct['Dp']), float(a.horizon * 3600), float(MIN_TRANSFER), float(CLAIM_EXTRA),
            1 if a.split == 'on' else 0, len(gl), gt.ctypes.data_as(ct['Ip']), gs_.ctypes.data_as(ct['Ip']),
            c_['W'], c_['seen'].ctypes.data_as(ct['Ip']), c_['chain_seen'].ctypes.data_as(ct['Ip']),
            int(c_['stamp'][0]),
            o['to'].ctypes.data_as(ct['Ip']), o['at'].ctypes.data_as(ct['Dp']),
            o['trip'].ctypes.data_as(ct['Ip']), o['got'].ctypes.data_as(ct['U64p']),
            o['walk'].ctypes.data_as(ct['Ip']), o['k'].ctypes.data_as(ct['Ip']),
            o['kk'].ctypes.data_as(ct['Ip']), o['total'].ctypes.data_as(ct['LLp']))
        if n < 0: raise MemoryError(f'flight_menu_top failed ({n})')
        c_['stamp'][0] += 1 + int(c_['p']['fptr'][stop + 1] - c_['p']['fptr'][stop])
        c_['total'][0] += int(o['total'][0])
        out = []
        gw = o['got']
        for i in range(n):
            w_ = int(o['walk'][i])
            out.append(Opt(int(o['to'][i]), float(o['at'][i]), c_['tkey'][int(o['trip'][i])],
                           unpack_states(gw[i * 4:(i + 1) * 4], N_STATES),
                           None if w_ < 0 else w_, (int(o['k'][i]), int(o['kk'][i]))))
        return out

    def menu_c(stop, t, aboard, collected, goal):
        """rides_from + sort_opts for best_first, in C: the top --width options, as Opt, in the same order."""
        if CM.get('flight'): return _flight_menu(stop, t, aboard, collected, goal)
        c_ = CM; p = c_['p']; o = c_['o']
        cm = 0
        for y_ in collected: cm |= 1 << y_
        cap = np.ascontiguousarray(ceiling(collected), dtype=np.float64)
        gl = [g for g in (goal or ()) if g[0] != 'hop']       # hop goals are matched in Python, not C
        gt = np.array([c_['tid'][g[0]] for g in gl], dtype=np.int32) if gl else np.zeros(1, np.int32)
        gs_ = np.array([int(g[1]) for g in gl], dtype=np.int32) if gl else np.zeros(1, np.int32)
        ab = c_['tid'].get(aboard, -2) if aboard is not None else -2
        # stamps grow by one per footpath neighbour; reset well before int32 wraps
        if c_['stamp'][0] > 2_000_000_000: c_['seen'][:] = 0; c_['stamp'][0] = 0
        n = c_['lib'].menu_top(int(stop), float(t), int(ab), cm, R.N, N_STATES, len(c_['tid']),
                               p['bptr'], p['bconn'], p['bdep'], p['tptr'], p['tconn'], p['conn_pos'], p['ctrip'],
                               p['cto'], p['arr'], p['dep'], p['state'], p['city_trip'], p['useful'],
                               1 if a.city_hop else 0,
                               p['fptr'], p['fto'], p['fw'],
                               p['wptr'], p['wy'], p['ww'], p['L'], p['L_end'],
                               cap.ctypes.data_as(c_['Dp']), float(a.horizon * 3600), float(MIN_TRANSFER),
                               1 if a.split == 'on' else 0, len(gl), gt.ctypes.data_as(c_['Ip']),
                               gs_.ctypes.data_as(c_['Ip']), c_['W'],
                               c_['seen'].ctypes.data_as(c_['Ip']), int(c_['stamp'][0]),
                               o['to'].ctypes.data_as(c_['Ip']), o['at'].ctypes.data_as(c_['Dp']),
                               o['trip'].ctypes.data_as(c_['Ip']), o['got'].ctypes.data_as(c_['Up']),
                               o['walk'].ctypes.data_as(c_['Ip']), o['k'].ctypes.data_as(c_['Ip']),
                               o['kk'].ctypes.data_as(c_['Ip']), o['total'].ctypes.data_as(c_['LLp']))
        if n < 0: raise MemoryError('menu_top failed')
        # the C side advanced the stamp once per neighbour it visited; move ours past anything it used
        c_['stamp'][0] += 1 + len(R.foot.get(stop, ()))
        c_['total'][0] += int(o['total'][0])
        out = []
        for i in range(n):
            g_ = int(o['got'][i]); w_ = int(o['walk'][i])
            out.append(Opt(int(o['to'][i]), float(o['at'][i]), c_['tkey'][int(o['trip'][i])],
                           frozenset(y for y in range(N_STATES) if g_ >> y & 1),
                           None if w_ < 0 else w_, (int(o['k'][i]), int(o['kk'][i]))))
        if a.city_hop:
            # City journeys come whole from Python (city_hops) and C left city trips out, so the top --width of
            # everything is the top --width of C's head plus the hops: re-sort the union with the same key.
            capl_ = cap.tolist()
            city_hops(stop, t, aboard, collected, cap, capl_, _endl_list(),
                      lambda w_, t_, k_, g_, wk_=None, sg_=(), lg_=(): out.append(Opt(w_, t_, k_, frozenset(g_), wk_, sg_, lg_)))
            # Uncapped (a proof run): every option is pushed whatever its rank, so the sort only sets push order and
            # was 10% of the run (Nov 1). Capped runs and --menu check sort exactly as before.
            if a.width < UNCAPPED or goal:
                sort_opts(out, collected, lambda o_: len(o_[3] - collected), t, goal=goal)
                out[c_['W']:] = [o_ for o_ in out[c_['W']:] if o_.legs][:a.hop_slots]   # --hop-slots
        return out

    def pair_dead(stop, t, collected):
        """Is this node owing a pair it can no longer collect in either order? Counted, so a check that
        never fires says so instead of looking like it is working. The pop-side owed-state kill was deleted
        for exactly that reason: its counter read 0 of 13404."""
        if PT is None: return False
        owed = [y for y in range(N_STATES) if y not in collected]
        if len(owed) < 2: return False
        if PT.dead(int(stop), float(t), owed):
            pair_kills[0] += 1
            if hasattr(PT, 'worst'):          # which pair is the one it cannot collect: counting only
                _m, y_, z_ = PT.worst(int(stop), float(t), owed)
                if y_ >= 0: pair_by[(min(y_, z_), max(y_, z_))] += 1
            pair_at[int(stop)] += 1
            return True
        return False

    pri_fn = [None]

    def node_slack(stop, t, collected):
        """Room before the most urgent owed state closes at this node: min over owed y of L[y][stop], clamped by
        L_end[stop], minus the clock. 48 lookups, not a full ceiling() over every stop."""
        owed = [y for y in range(N_STATES) if y not in collected]
        m = float(L_end[stop])
        if owed: m = min(m, float(L[owed, stop].min()))
        return m - t

    def ceiling(collected):
        """Per stop, the latest you could get off there and still owe nothing you cannot collect.

        The same test as looping every owed state for every candidate, but done once for the node instead of
        once per ride: one node offered 1674890 candidate alights, and at up to 48 checks each that was tens
        of millions of comparisons per node, which took the search from 103 nodes/s to 2. numpy takes the
        column-wise minimum over the owed rows in about a millisecond and the answer is identical."""
        c_ = ceil_cache.get(collected)
        if c_ is not None: return c_
        owed = [y for y in range(N_STATES) if y not in collected]
        if not owed: return L_end
        c_ = np.minimum(L[owed].min(axis=0), L_end)
        c_.flags.writeable = False      # shared by every node with this set; nothing may write into it
        if len(ceil_cache) >= CEIL_CACHE_MAX[0]: ceil_cache.pop(next(iter(ceil_cache)))
        ceil_cache[collected] = c_
        return c_
    # Nodes in one layer share collected sets heavily, and the owed-row min was 10% of a proof run's time
    # (py-spy on proofQ, Nov 1). 4096 rows of 59283 float64 is about 2 GB, oldest out first.
    ceil_cache = {}

    class Menu:
        """The option list, deduplicated as it is built rather than afterwards.

        `undominated` applied to a finished list saves the sort and the ranking, but not the building, and
        building is where the profiler put 46% of the search. The fix is only a matter of when the test
        runs: keep a front per destination and offer each candidate to it as the loops produce it, so the
        million never exists. Same rule, same survivors.

        It also moves the expensive part. A candidate's `frozenset(got)` was allocated a million times per
        node; the live set answers the subset test just as well, so only the survivors are frozen, which is
        about a thousand.
        """
        __slots__ = ('front', 'back')

        def __init__(self, back=False):
            self.front = defaultdict(list); self.back = back

        def add(self, where, when_, trip, got, walk=None, seg=(), legs=()):
            fr = self.front[where]
            for g, w, _ in fr:
                if (w - MIN_TRANSFER >= when_ if self.back else w + MIN_TRANSFER <= when_) and got <= g:
                    return
            keep = frozenset(got)
            fr[:] = [e for e in fr
                     if not ((when_ - MIN_TRANSFER >= e[1] if self.back else when_ + MIN_TRANSFER <= e[1])
                             and e[0] <= keep)]
            fr.append((keep, when_, Opt(where, when_, trip, keep, walk, seg, legs)))

        def list(self):
            return [e[2] for fr in self.front.values() for e in fr]

    def undominated(cands, back=False):
        """Drop the options that another option can already do everything of.

        A node's menu is mostly the same decision written out many times: three nested loops, over footpath
        neighbours, over trips leaving each, and over every downstream stop of each trip. One node on the
        control offered 1674890 options for 1135 distinct destinations.

        The test has to respect the fact that a node carries the trip it is aboard. A chain still on trip T
        can ride on without paying anything; a chain that reached the same stop on something else has to pay
        MIN_TRANSFER to board T. So arriving earlier with at least as many states is NOT enough to dominate:
        the earlier arrival has to be early enough to have boarded whatever the later one was going to stay
        on. That is exactly MIN_TRANSFER of slack, and with it the rule is safe, because anything the
        discarded option could do next the survivor can do too.

          forward:   A beats B at the same stop when got_A covers got_B and at_A + MIN_TRANSFER <= at_B
          backward:  A beats B at the same stop when got_A covers got_B and bt_A - MIN_TRANSFER >= bt_B

        Backward mirrors it because there a later boarding time is the better one: it leaves the start of
        the route later, which is what backward is maximising.
        """
        front = defaultdict(list)          # stop -> [(states gained, time, option)]
        for o in cands:
            where, when_ = o[0], o[1]
            got = o[3]
            fr = front[where]
            beaten = False
            for g, w, _ in fr:
                if (w - MIN_TRANSFER >= when_ if back else w + MIN_TRANSFER <= when_) and got <= g:
                    beaten = True; break
            if beaten: continue
            fr[:] = [(g, w, oo) for g, w, oo in fr
                     if not ((when_ - MIN_TRANSFER >= w if back else when_ + MIN_TRANSFER <= w) and g <= got)]
            fr.append((got, when_, o))
        return [oo for fr in front.values() for _g, _w, oo in fr]

    def anatomy(opts, al, trip, n_new):
        """How much of a node's option list is choice and how much is the same choice written out again.

        A node on the control offered 1156415 options, of which 1156403 collected nothing, and no ranking
        rescued the one the route needs: Saint George sat 486373rd by hours-per-state and 509148th by slack.
        That is a clue about the representation, not the ranking. The list is built by three nested loops,
        over footpath neighbours, over trips leaving each, and over every downstream stop of each trip, so
        the same physical decision appears once per stop you could ride to.

        Exact dominance says which of those are real. For one destination, only the earliest arrival for
        each distinct set of states gained can ever matter: anything arriving later having gained no more is
        worse in both quantities the search uses, elapsed time and states held, so discarding it cannot lose
        a route. That is the same test already trusted between nodes, applied inside one node's menu.
        """
        by_to = defaultdict(list)
        for o in opts: by_to[o[0]].append(o)
        survivors = undominated(opts)
        kept, ctrl_rank = len(survivors), None
        for i, o in enumerate(sorted(survivors, key=lambda o: (n_new(o) == 0, o[1])), 1):
            if o[0] == al and o[2] == trip and o.walk is None: ctrl_rank = i; break
        print(f'         anatomy: {len(opts)} options -> {len(by_to)} destinations -> {kept} after exact '
              f'dominance ({100.0 * kept / max(1, len(opts)):.2f}%)'
              + (f'; the control\'s ride is {ctrl_rank} of them' if ctrl_rank else ''), flush=True)

    def sort_opts(opts, collected, n_new, t, back=False, goal=None):
        """Order a node's candidate rides, by slack when asked for it and by the old keys otherwise.

        Slack is how much room a move leaves before the first state it can no longer collect: for a ride
        that puts you at `to` at `at`, the minimum over everything still owed of `L[y][to] - at`, read
        straight off the deadline tables rather than estimated. `ceiling` already returns that minimum per
        stop for the node's owed set, in one numpy pass, so the whole list costs one column-wise min plus a
        subtraction per option.

        It is here because hours per new state, the old key, is a local measure and this route's value is
        not local. Measured against the control it disagrees at twelve of forty legs. The Silver Meteor
        carries Georgia, South Carolina, North Carolina and Virginia in fourteen hours and ranks last of
        thirteen collecting options, beaten by every short hop that takes one state in twenty minutes.
        Saint George, which is the only way south, ranks 486373rd of 1156403 positioning ones because it
        is scored on how little time it burns. Slack asks a different question: after this ride, how close
        am I to losing the state I can least afford to lose. A long haul that collects four states shrinks
        the owed set and can raise it; a five minute hop that goes nowhere cannot.

        The split between rides that collect and rides that do not is the first key in every mode, so no
        positioning ride can ever outrank a collecting one however much better it is. It was kept on an
        argument, not a measurement: the group ranks looked fine and dropping it would let a hop that
        changes nothing outrank a real ride whenever both are comfortable. That argument is exactly the
        shape this project keeps getting burned by, a summary judgement in front of a number the tables can
        give exactly, so `--split off` removes it and the control replay says which is right. Spokane to
        Pasco, Saint George and Memphis to Holmes are the legs it can erase.
        """
        grp = (lambda o: n_new(o) == 0) if a.split == 'on' else (lambda o: False)
        gs = goal or ()
        # A --city-hop move is a goal move when it ends where the fastest chain leaves city transit (goal_first adds
        # ('hop', stop)). Matching its first leg's trip instead promoted too many hops and pushed two intercity
        # legs of X out of the width (37 -> 35 of 42, Oct 19).
        pre = ((lambda o: (0 if (o.trip, int(o.stop)) in gs or (o.legs and ('hop', int(o.stop)) in gs) else 1,
                           grp(o))) if gs else
               (lambda o: (grp(o),)))
        if a.order == 'slack' and L is not None:
            cap = ceiling(collected)
            capl = cap.tolist()                      # 1.15M numpy scalar reads per node is not affordable
            endl = L_end.tolist()

            def slack(o):
                to, at, got = o.stop, o.time, o.got     # by name: the tuple has grown once and will again
                if not (got - collected): return capl[to] - at      # owed unchanged, the node's own ceiling
                owed_after = [y for y in range(N_STATES) if y not in collected and y not in got]
                if not owed_after: return endl[to] - at
                return min(float(L[owed_after, to].min()), endl[to]) - at

            opts.sort(key=lambda o: pre(o) + (-slack(o),))
        elif a.order in ('rate', 'slack'):      # 'slack' lands here only backward, which has no tables
            opts.sort(key=lambda o: pre(o) + (((t - o[1]) if back else (o[1] - t)) / max(1, n_new(o)),))
        elif a.order == 'states':
            opts.sort(key=lambda o: pre(o) + (-n_new(o), -o[1] if back else o[1]))
        else:
            opts.sort(key=lambda o: pre(o) + (-o[1] if back else o[1],))
        # Re-rank the head by the pair margin. The slack key asks how close a move leaves the chain to
        # losing the single state it can least afford; the pair table answers the same question one step
        # deeper, and it is the deeper one the deep chains actually lose on. The run-1 chain was never
        # short on any single state, it was short on CA-then-WA, and no amount of single-state slack could
        # have seen that.
        #
        # Only the head, because PT.worst reads a 9 KB block per option and a node offers thousands. The
        # primary sort has already put the plausible moves in front, so this re-orders the shortlist that
        # --width will cut from rather than scoring the whole menu. Decorate-sort-undecorate, so each
        # option is priced once rather than once per comparison.
        if PT is not None and a.rerank:
            k = min(a.rerank, len(opts))
            dec = []
            for o in opts[:k]:
                owed_ = [y for y in range(N_STATES) if y not in collected and y not in o.got]
                m_ = PT.worst(int(o.stop), float(o.time), owed_)[0] if len(owed_) >= 2 else float('inf')
                dec.append((grp(o), -m_, o))
            dec.sort(key=lambda d: d[:2])
            opts[:k] = [d[2] for d in dec]
        return opts

    goal_scans = [0]; goal_keys = (set(), set())   # distinct (stop, t) and (stop, t, t_end): could a cache hit?
    from collections import OrderedDict
    goal_cache = OrderedDict(); goal_hits = [0]; GOAL_CACHE_N = int(os.environ.get('HF_GOAL_CACHE') or 300)
    dead_end = defaultdict(lambda: [0, 0, 0])   # stop -> [dead ends, of them at >= 25 states, deepest state count]
    goal_cap_end = os.environ.get('BUS48_GOAL_FULLSCAN') != '1'   # 1 = the old unbounded goal scan
    menu_checked = [0]

    def goal_first(stop, t, collected):
        """The first ride of the fastest chain to each state still owed.

        Every scoring function tried so far measures comfort: slack asks how much room a move leaves before
        the first state it could lose, and the pair margin asks the same about pairs. Measured against the
        control both are wrong in the same direction, because the control's moves are not comfortable. At
        Conway it takes a move leaving +24.6 h of pair margin when +57.7 h was on offer, giving up
        thirty-three hours; at Pasco it takes +1.9 h with the whole East still owed. Those are forced moves,
        and forcedness is not comfort. No amount of tuning a comfort score finds them: Saint George is
        21586th of 21638 by slack and 13534th by pair margin, and the width is 12.

        So ask a different question, and ask the timetable rather than a score. One forward scan from this
        node gives the earliest arrival everywhere. For each owed state, the earliest arrival at any of its
        stops is the fastest way to get it, and the chain is recoverable from the predecessor arrays. The
        first RIDE of that chain is a move worth having, whatever it collects on its own. Spokane to Pasco
        collects one state in a few hours and is the first ride of the fastest chain to Oregon and Idaho;
        the ride toward Saint George collects nothing and is the first ride of the fastest chain to Arizona
        and Nevada.

        This deliberately offers no new kind of move. It re-ranks rides already on the menu, so the leg
        tuple, route_record, dominance and `aboard` are all untouched. A composite move that carried its own
        multi-leg path would have to be threaded through every one of those, which is the shape be64aa9 went
        wrong in: a field added to the legs the search pushes and not to the ones it writes.

        Costs one scan, measured at 30 ms against a per-node budget of about 40 ms, so it roughly halves
        throughput. Whether that trade is worth it is what the replay and then a run at equal budget say.

        Seeds the scan not aboard (trip -1). A node riding through can therefore have its own continuation
        under-promoted rather than over-promoted, which is the safe direction, and is worth fixing only if
        the idea earns it.
        """
        if not a.goal or END_ST is None: return None
        goal_scans[0] += 1
        capg = ceiling(collected)       # one numpy min over the owed rows, the same call sort_opts makes
        # Stop the scan at the latest time any stop of an owed state is still worth reaching. Exact whenever the
        # chosen stop leaves room (sc >= 0): its arrival and whole predecessor chain are unchanged. NOT exact when
        # every way into y arrives after capg (all sc < 0): capg is the min over ALL owed states, so that only
        # means y cannot be collected first, not that the node is dead, and the old scan then promoted the
        # least-bad direct chain to y where this one promotes nothing for y. A ranking change in a near-dead
        # regime; the X replay with --goal was byte-identical both ways (review, Oct 12). Most of the goal scan's
        # 40 ms a node was spent scanning days past this point. BUS48_GOAL_FULLSCAN=1 restores the old scan.
        t_end = None
        if goal_cap_end:
            owed_st = [st_arr[y] for y in range(N_STATES) if y not in collected and y in st_arr]
            if owed_st:
                cmax = max(float(capg[sa].max()) for sa in owed_st)
                if np.isfinite(cmax): t_end = cmax
        goal_keys[0].add((int(stop), float(t))); goal_keys[1].add((int(stop), float(t), t_end))
        # The scan depends only on (stop, t, t_end), and a search repeats those: measured Nov 29 on a flight repair,
        # 62382 scans over 28329 distinct starts. Cached (LRU, HF_GOAL_CACHE entries, ~0.2 MB each; 300 by default: 1500 x 8 workers grew each to ~14 GB and stalled a search, Nov 29); exact, since the
        # key is every input and the arrays are only read.
        gk = (int(stop), float(t), t_end)
        pred = goal_cache.get(gk)
        if pred is None:
            _h, _t, _l, pred = R._scan_fast(np.array([int(stop)]), np.array([float(t)]),
                                            np.array([-1], dtype=np.int32), a.end, want_pred=True, t_end=t_end)
            goal_cache[gk] = pred
            if len(goal_cache) > GOAL_CACHE_N: goal_cache.popitem(last=False)
        else:
            goal_cache.move_to_end(gk); goal_hits[0] += 1
        best_ = pred['best']; conn_ = pred['conn']; walk_ = pred['walk']; bstop_ = pred['bstop']
        ct = R._fa['ctrip']
        out = set()
        for y in range(N_STATES):
            if y in collected: continue
            sa = st_arr.get(y)
            if sa is None: continue
            v = best_[sa]
            fin = np.isfinite(v)
            if not fin.any(): continue
            # Score a way of collecting y by the slack it LEAVES, not by when it first touches y. Arrival
            # time measures the wrong end of the detour: you have to come back and carry on. Marks Amtrak
            # is reachable from Memphis at 06:25 and the MS line beyond Holmes at 06:26, so arrival calls
            # Marks the winner by a minute, and corridor_probe measures the two moves at 12.3 h against
            # 2.5 h. The difference is entirely in the return, which arrival time cannot see.
            #
            # cap[s] - best[s] is exactly that: the node's own ceiling at s, which is the latest you could
            # be at s and still collect everything owed and finish, minus when you would get there. Marks
            # is a once-a-day Delta stop so its ceiling is early and the slack is tiny; Holmes has MATA
            # service back to Airways so it is large. Same table the search already prunes with, no new
            # quantity and no threshold.
            sc = capg[sa] - v
            s_ = int(sa[int(np.argmax(np.where(fin, sc, -np.inf)))])
            first = None; by_ride = False   # as in _route_fast: a walk off a ride into b leaves b by that ride
            chain = []                      # (trip, alight stop), last ride first
            for _ in range(400):            # a chain longer than this is a predecessor loop, not a route
                if not by_ride and walk_[s_] >= 0:
                    by_ride = bool(pred['walk_ride'][s_]); s_ = int(walk_[s_])
                elif (k_ := int(pred['rconn'][s_] if by_ride else conn_[s_])) >= 0:
                    by_ride = False
                    first = (R.ctrip[k_], s_)       # overwritten each step back, so it ends on the earliest
                    chain.append(first)
                    s_ = int(bstop_[int(ct[k_])])
                else:
                    break
            if first: out.add(first)
            if a.city_hop and chain:
                # --city-hop: the goal move is the city journey as a whole, named by where the chain gets off
                # its leading city rides. A hop picks its own rides, so matching the first ride's trip misses
                # it (the Salt Lake airport hop stayed at 110 of 316); the stop it ends at does not.
                chain.reverse()
                if chain[0][0] in city_trip_key:
                    i_ = next((i for i, c in enumerate(chain) if c[0] not in city_trip_key), len(chain))
                    out.add(('hop', int(chain[i_ - 1][1])))
        return out

    def alight_ok(to, at, owed_after):
        """Is getting off here survivable? Every state still owed has to remain collectible from this stop at
        this time, and the end has to remain reachable. Exact, straight from the deadline tables.

        This replaces counting services at the stop, which was a guess and a wrong one. The Barstow Amtrak
        depot has two services, and California is already collected by the time the route reaches it, so no
        rule built on busyness or on new states would ever stop there, and the Southwest Chief leaves from
        nowhere else. Conway has five and survives only because Arkansas happens to be new there. Nick named
        both as the tests, and the old rule failed both."""
        if L is None: return nserv.get(to, 0) >= a.hub
        if at > L_end[to]: return False
        col = L[:, to]
        for y in owed_after:
            if at > col[y]: return False
        return True

    def rides_from(s, t, aboard, collected, cap=None, raw=False):
        """The menu at stop s at time t: (alight stop, alight time, trip, states it collects).
        Riding on the trip already boarded needs no transfer; anything else does."""
        menu = Menu() if (a.dedupe and not raw) else None
        out = []
        push = menu.add if menu is not None else (
            lambda w_, t_, k_, g_, wk_=None, sg_=(), lg_=(): out.append(Opt(w_, t_, k_, frozenset(g_), wk_, sg_, lg_)))
        all_states = range(N_STATES)
        if cap is None and L is not None: cap = ceiling(collected)
        # Plain lists for the two deadline arrays, and only once `cap` is actually filled in: reading them
        # before that line left capl as None while cap was not, and every candidate then died on a
        # subscript. Every check below indexes these once per candidate, and a numpy scalar read is an
        # order slower than a list one, which at hundreds of millions of candidates is tens of seconds.
        capl = cap.tolist() if cap is not None else None
        endl = L_end.tolist() if L is not None else None
        # Every footpath the router built, with no second opinion. This line used to drop any link costing
        # more than a made-up 1200, which is seconds, so it silently hid every local-transit hop longer than
        # twenty minutes: Memphis to Bellevue at Carr, Salt Lake City Intermodal to the Salt Lake Express
        # shop, Barstow Station to the depot. Those are the hops the reference route cannot do without, and
        # losing the Memphis one cost it Mississippi, after which alight_ok correctly refused every stop from
        # Kansas onward because Mississippi could no longer be collected. time_router already decides what is
        # walkable and what needs local transit; deciding again here only throws its answer away.
        if FLIGHTS:
            # landside: the node is a claim alight (CLAIM_EXTRA after the landing); ground: landside or off a drive
            landside = aboard is not None and (float(t) - CLAIM_EXTRA) in _arr_at.get((aboard, s), ())
            ground = landside or aboard is None or aboard in R.is_drive
        for j, w in [(s, 0)] + list(R.foot.get(s, ())):
            t_ok = t + w + (0 if j == s else 0)
            times = dep_times.get(j)
            if not times: continue
            i = bisect.bisect_left(times, t_ok)
            seen = set()
            while i < len(times) and times[i] <= t_ok + a.horizon * 3600:
                k = board_at[j][i]; i += 1
                key = R.ctrip[k]
                if key in seen: continue
                if a.city_hop and key in city_trip_key: continue     # offered whole, by city_hops below
                if FLIGHTS:
                    drive_ = key in R.is_drive
                    if drive_:
                        # a drive departs every few minutes; only the first one after t can matter (a later one
                        # arrives later with the same countries), so each drive chain is offered once
                        if key[1].split('|')[0] in seen: continue
                    same_ac = j == s and (key == aboard or key == R.next_plane.get((aboard, s)))
                    if same_ac and (not landside or R.same_plane[s]): pass      # aboard, or the clause
                    elif drive_ and ground: pass                                # on the ground already
                    elif R.dep[k] < t_ok + MIN_TRANSFER: continue
                # staying aboard is free only on the same trip at the same stop; if this came from a stop
                # walked to, the chain got off and walked, so it pays the transfer like anything else
                elif not (key == aboard and j == s) and R.dep[k] < t_ok + MIN_TRANSFER: continue
                seen.add(key[1].split('|')[0] if FLIGHTS and key in R.is_drive else key)
                cs = trip_conns[key]
                p = int(conn_pos[k])
                got = set()
                fresh = False        # has this ride collected anything the chain did not already hold?
                fl_ = FLIGHTS and key not in R.is_drive
                for kk in cs[p:]:
                    to = int(R.cto[kk]); st = int(R.state[to])
                    if fl_:
                        got = {st} if st >= 0 else set()       # a flight claims only where you get off
                        fresh = st >= 0 and st not in collected
                    elif st >= 0:
                        got.add(st)
                        if st not in collected: fresh = True
                    at = float(R.arr[kk])
                    if cap is not None:
                        # The ride's own new states are not owed after it, so they may exceed the ceiling,
                        # and that is the only reason this is not simply a lookup. Until the ride collects
                        # something the chain does not already hold, the exception cannot apply and the pair
                        # of tests below is exactly `at > cap[to]`: `any(at > L[y][to] for y in owed)` is
                        # `at > min over owed`, and cap is that same minimum already clamped by L_end.
                        #
                        # The test is whether anything NEW was collected, not whether `got` is empty. `got`
                        # holds every state the ride passes through and every stop sits in a state, so it is
                        # non-empty from the first stop onward and an emptiness test almost never fires. The
                        # first version of this checked emptiness, on the stated reasoning that "most stops
                        # a ride passes add no state", which confuses adding no NEW state with `got` being
                        # empty. It left the generator at 215M calls, barely fewer per node than before.
                        if not fresh:
                            if at > capl[to]: continue
                        else:
                            if at > capl[to] and any(at > L[y][to] for y in all_states
                                                     if y not in collected and y not in got): continue
                            if at > endl[to]: continue
                    elif not alight_ok(to, at, [y for y in all_states if y not in collected and y not in got]):
                        continue
                    # --city-stops useful: ride through city-transit stops where getting off cannot matter
                    if not useful_l[to] and key in city_trip_key and R.state[to] == R.state[j]: continue
                    if fl_ and fresh:
                        # two ways off a flight in a country not yet held: claim it (landside, ready CLAIM_EXTRA
                        # later) or connect airside without claiming (the run lands in Istanbul and Nairobi and
                        # connects in 50 min, claiming them on a later visit)
                        push(to, at + CLAIM_EXTRA, key, got, None, (k, kk))
                        push(to, at, key, set(), None, (k, kk))
                    else:
                        push(to, at, key, got, None, (k, kk))
                    # Stepping over the line on foot is how the route takes Mississippi, but it is a move, not
                    # a freebie: you get off, walk out, and walk back, and only then carry on. Crediting it at
                    # every stop a ride passes, for nothing, let the search collect states it never visited in
                    # zero time. Charge both directions, leave the vehicle, and offer it as its own option.
                    for y, w in walkin.get(to, ()):
                        if y in got or y in collected: continue
                        at2 = at + 2 * w
                        # `L[y][to]` is the latest you can be at `to` and still collect y and finish, and
                        # it already prices the walk. Testing it at at2, after charging 2w, charges the walk
                        # twice and can refuse a walk-in that is comfortably feasible: exactly the shape
                        # that has cost Mississippi before. The question "can I still collect y from here"
                        # is asked at `at`, before walking; the end has to remain reachable at at2, after.
                        if cap is not None and (at2 > endl[to] or at > L[y][to]): continue
                        if cap is not None and at2 > capl[to] and any(
                                at2 > L[z][to] for z in all_states if z not in collected and z not in got and z != y):
                            continue
                        push(to, at2, key, got | {y}, y, (k, kk))
        if a.city_hop: city_hops(s, t, aboard, collected, cap, capl, endl, push)
        return menu.list() if menu is not None else out

    best = [None]; limit = [a.target * 3600]; seen_nodes = [0]; t_run = time.time(); deepest = [0]
    # HF_FLOOR (hours, Nov 18 2026): a segment that ends at a daily hinge has a floor, and every route under it finishes
    # the trip at the same moment. With it set, a found route no longer tightens the limit below the floor, so the
    # search keeps finding routes under it; each is kept in alts (up to HF_KEEP, default 40) for ranking by checked-ness.
    FLOOR = float(os.environ.get('HF_FLOOR') or 0) * 3600; KEEP = int(os.environ.get('HF_KEEP') or 40)
    alts = []; alt_keys = set()

    def _save_deep():
        # the deepest chain, saved as it improves, so a run that stalls can be stopped without losing it (Nov 6: a
        # search stuck at 153/197 had to be left running for hours only to write this at the end)
        if not a.out:
            return
        try:
            sp_, pa_, co_ = deep_path[0]
            tmp_ = a.out + '.deepest.tmp'
            with open(tmp_, 'wb') as fh_:
                pickle.dump(route_record(pa_, sp_, co_, False, back), fh_)
            os.replace(tmp_, a.out + '.deepest')
        except Exception as e_:
            print(f'  (deepest chain not saved: {e_})', flush=True)
    last_q = [None]      # the frontier as the budget ran out, for the exit census
    # The deepest chain, win or not. A run that stalls at 31 of 48 is the interesting input for
    # repair_probe: the question it answers is how many of the twenty it still owes are sitting in
    # dead time the chain is already spending. Keeping only completed routes threw that away.
    deep_path = [None]
    beat = [time.time()]
    budget = [a.budget]; qhist = []     # qhist: (time, frontier) per heartbeat, for --extend
    stop_seen = [-1e9]

    def over_budget():
        """Out of time or nodes. With --extend, a run whose frontier is still falling at the budget gets another
        --extend-step seconds, up to --extend hours in all: proofQ's queue turned at 7.7 h and was falling 53/s
        when its fixed 12 h ran out, and the run could not be saved (Nov 1). Falling means smaller than it was
        --extend-step seconds before; a flat or growing frontier stops as before."""
        if seen_nodes[0] > a.nodes: return True
        el = time.time() - t_run
        if a.out and el - stop_seen[0] >= 2:     # OUT.stop ends the run as the budget would, route written (Nov 17)
            stop_seen[0] = el                    # checked every 2 s at most: a stat on /mnt/c costs ~1 ms
            if os.path.exists(a.out + '.stop'):
                print(f'  [{el:5.0f}s] {a.out}.stop found: stopping as if out of budget', flush=True)
                return True
        if el <= budget[0]: return False
        if a.extend and budget[0] + a.extend_step <= a.budget + a.extend * 3600 and qhist:
            old = [f for t_, f in qhist if t_ <= el - a.extend_step]
            if old and qhist[-1][1] < old[-1]:
                budget[0] += a.extend_step
                print(f'  [{el:5.0f}s] frontier {old[-1]} -> {qhist[-1][1]} over the last {a.extend_step:.0f} s: '
                      f'budget extended to {budget[0]:.0f} s', flush=True)
                return False
        return True

    def heartbeat(n_front):
        """Print every 30 s regardless of progress. Reporting only on new depth makes a search that is
        grinding at a plateau look exactly like one that has hung, which cost a manual check of CPU time."""
        now = time.time()
        if now - beat[0] < 30: return
        beat[0] = now
        qhist.append((now - t_run, n_front))
        print(f'  [{now - t_run:5.0f}s] still {deepest[0]}/{NEED}, {seen_nodes[0]} nodes '
              f'({seen_nodes[0] / max(now - t_run, 1):.0f}/s), {n_front} in frontier, {sum(len(v) for v in dom_stop.values())} kept',
              flush=True)
    # Dominance by proof, not by coincidence. Keying on an identical set of collected states only ever
    # merges two chains that happen to hold exactly the same 48-bit set, so twenty states reached in a
    # different order never merge and the frontier fills with permutations of the same progress: backward
    # sat at 20/48 for ten minutes at full CPU with 3.9 GB of them. What actually licenses discarding a
    # chain is that another one at the same stop, no later, holds AT LEAST its states, because anything the
    # weaker chain can still do the stronger one can do too. States live in a 48-bit int here so the
    # superset test is one AND.
    dom_stop = defaultdict(list)   # stop -> [(states bitmask, elapsed, aboard)]
    foot_drops = [0]               # --foot-dom: popped nodes covered by a later copy a footpath away
    front_drops = [0, 0, 0, 0]     # --front-dom: not queued (an expanded twin), swept as beaten by an expanded /
                                   # a queued node, not queued (a queued twin)
    dom_eq, queued_eq = {}, {}     # --front-dom: (stop, states) -> earliest time expanded / queued, on any trip
    next_dom = [200000]            # --front-dom all: frontier size at which the next dominance sweep runs

    def bits(cs):
        m = 0
        for y in cs: m |= 1 << y
        return m

    _MASK = {}                     # --front-dom: bitmask per distinct collected set (the sets are shared via CANON)
    def mask_of(cs):
        m = _MASK.get(cs)
        if m is None: m = _MASK[cs] = bits(cs)
        return m

    # A node at the same stop with a superset of the states, there no later, dominates, but not when the beaten
    # node is still aboard a trip the survivor is not: staying on needs no transfer, boarding fresh needs
    # MIN_TRANSFER, so the survivor must have been there that much earlier (the --dedupe seam, closed Nov 1).
    def _beats(m, sp, ab, mask, spent, aboard):
        return (m & mask) == mask and sp <= spent and (ab == aboard or aboard is None or sp + MIN_TRANSFER <= spent)

    def dominated(stop, mask, spent, aboard):
        for m, sp, ab in dom_stop[stop]:
            if _beats(m, sp, ab, mask, spent, aboard): return True
        return False

    def remember(stop, mask, spent, aboard):
        lst = [e for e in dom_stop[stop] if not _beats(mask, spent, aboard, *e)]
        lst.append((mask, spent, aboard)); dom_stop[stop] = lst

    dom = {}       # (stop, collected, aboard) -> best time EXPANDED, read when popping
    queued = {}    # the same key -> best time already SITTING in the frontier, read only when pushing.
                   # These have to stay apart. Writing a pushed node's own time into dom would make it fail
                   # its own check the moment it is popped, so every node would prune itself.
    # One shared object per distinct collected set (HFCYTTEC, Nov 9): a frozenset of ~190 states is 8.4 KB, and a
    # 12M-node frontier held one copy per node, ~100 GB. Nodes with equal sets now point at the same frozenset, so the
    # values (and so every comparison, hash and dominance key) are unchanged.
    CANON = {}
    NEED = a.states

    def dfs(stop, t, collected, aboard, path):
        if over_budget(): return
        seen_nodes[0] += 1
        spent = (t - T0) if not back else (T0 - t)
        if spent > limit[0]: return
        if len(collected) >= NEED and (END_ST is None or int(R.state[stop]) == END_ST):
            limit[0] = spent; best[0] = (spent, list(path), frozenset(collected))
            print(f'  [{time.time() - t_run:5.0f}s] FOUND {spent / 3600:.2f} h, {len(collected)} states, '
                  f'{len(path)} rides', flush=True)
            return
        if len(collected) > deepest[0]:
            deepest[0] = len(collected); deep_path[0] = (spent, list(path), frozenset(collected)); _save_deep()
            print(f'  [{time.time() - t_run:5.0f}s] {len(collected)}/{NEED} states, {spent / 3600:6.1f} h spent, '
                  f'at {R.stop_name[stop][:28]}, {len(path)} rides, {seen_nodes[0]} nodes; owes {owes(collected)}', flush=True)
        if L is not None:
            if t > L_end[stop]: return                        # the end is no longer reachable from here
            col = L[:, stop]
            for y in range(N_STATES):
                if y not in collected and t > col[y]: return  # y can no longer be collected before finishing
        key = (stop, collected, aboard)   # still aboard a through trip is not the same as standing here
        prev = dom.get(key)
        if prev is not None and prev <= spent: return
        dom[key] = spent
        opts = rides_from(stop, t, aboard, collected)
        # Order by hours per new state, not by how many states a ride collects. Sorting by states collected
        # sends the search onto the longest transcontinental trains first: from Huntington it took Detroit,
        # then New York, then Slidell, reaching 21 states in 6 rides having already spent 137 of its 238 h,
        # which cannot finish. What the route needs is states cheaply, so price each ride by what it costs
        # per state it adds, and let a positioning ride that adds none be judged on how little time it burns.
        # A ride that collects nothing is still sometimes necessary (Spokane to Pasco collects nothing, and
        # without it there is no way south), but it must never be tried first: scored on its own duration a
        # five minute local hop beats every real ride, and the search dithers. So state-collecting rides are
        # ordered ahead of positioning ones in every mode, and the modes differ only in how they rank within
        # those two groups.
        n_new = lambda o: len(o[3] - collected)
        sort_opts(opts, collected, n_new, t)
        for o in opts[:a.width]:
            to, at, trip, got, walk, seg = o[:6]
            new = collected | got
            path.append((trip, stop, to, t, at, walk, seg))
            dfs(to, at, new, trip, path)
            path.pop()

    def backward_search():
        """The mirror: stand at the end at its deadline, take rides that ARRIVE by now, ride back to where
        they started, and make the start as late as possible.

        Forward and backward differ in one way that is not cosmetic. Forward has both anchors, a start time
        and a deadline, so `L[y][stop]` can be precomputed once: the latest you could be somewhere and still
        collect y and finish. Backward deliberately leaves the start free, which is the whole reason to run
        it, so there is no second anchor to precompute against. The same question is still answerable
        exactly, just not in advance: one reverse scan from where the chain stands says the latest you could
        be at every stop and still get here in time, and a state is still collectible if any of its stops
        clears the earliest start the limit allows. One scan covers all 48 states, and it is a fact rather
        than an estimate, same as forward."""
        import heapq
        T_min = D - a.target * 3600        # no start earlier than this can come in under the limit
        arr_at = defaultdict(list)
        for k in range(len(R.dep)): arr_at[int(R.cto[k])].append(k)
        for v in arr_at.values(): v.sort(key=lambda k: R.arr[k])
        arr_times = {s_: [R.arr[k] for k in v] for s_, v in arr_at.items()}
        print(f'  indexed arrivals at {len(arr_at)} stops; no start before '
              f'{R.fmt_time(T_min, st_stops[END_ST][0])}', flush=True)

        def dense(sp):
            ns_stop = np.full(F.nt, -1, dtype=np.int32); ns_dep = np.full(F.nt, -np.inf)
            if sp is not None: ns_stop[sp[0]] = sp[1]; ns_dep[sp[0]] = sp[2]
            return ns_stop, ns_dep

        def still_collectable(stop, t, owed, need_more):
            """Could enough of the owed states still have been collected before standing here at t?

            Enough, not all. Demanding every owed state is only right when all 48 are wanted; with --states N
            fewer are needed and requiring the rest prunes chains that would have finished the test case."""
            if need_more <= 0: return True
            if not owed: return False
            lat, ok, k0, k1 = F.layer({int(stop): float(t)}, False, T_min, None)
            eff, _ = F.through(ok, k0, k1, np.ones(R.N, bool))
            vals = np.maximum(lat, eff)
            cnt = 0
            for y in owed:
                sa = st_arr.get(y)
                if sa is not None and float(vals[sa].max()) >= T_min:
                    cnt += 1
                    if cnt >= need_more: return True
            return False

        HUB = a.board_stops == 'hub'

        def transfer_in(x, bt2, key2, got2, seg2, leg2, collected, push):
            """--board-stops hub: city rides into interchange x by bt2 - MIN_TRANSFER, boarded at a hub (an
            intercity stop, a walk-in, or over a state line), each joined with the ride out of x into one move.
            The move's trip and seg are the FIRST ride's, the one a further step back may stay aboard; its legs
            are both rides, later one first, as the backward path stores them."""
            t_x = bt2 - MIN_TRANSFER
            times = arr_times.get(x)
            if not times: return
            i = bisect.bisect_right(times, t_x) - 1
            seen = set()
            while i >= 0 and times[i] >= t_x - a.city_horizon * 3600:
                k = arr_at[x][i]; i -= 1
                key = R.ctrip[k]
                if key in seen or key == key2 or key not in city_trip_key: continue
                seen.add(key)
                cs = trip_conns[key]
                got = set(got2)
                for n in range(int(conn_pos[k]), -1, -1):
                    kk = cs[n]
                    frm = int(R.cfrom[kk]); st_ = int(R.state[frm])
                    if st_ >= 0: got.add(st_)
                    bt = float(R.dep[kk])
                    if bt < T_min: break
                    if not hop_target_l[frm] and st_ == R.state[x]: continue
                    legs = (leg2, (key, frm, x, bt, bt2, None, (cs[n], k)))
                    push(frm, bt, key, got, None, (cs[n], k), legs)
                    for y2, w2 in walkin.get(frm, ()):
                        if y2 in got or y2 in collected: continue
                        if bt - 2 * w2 < T_min: continue
                        push(frm, bt - 2 * w2, key, got | {y2}, y2, (cs[n], k),
                             (leg2, (key, frm, x, bt - 2 * w2, bt2, y2, (cs[n], k))))

        def rides_into(s_, t, aboard, collected):
            """Rides that could have dropped you here by t: (board stop, board time, trip, states collected)."""
            menu = Menu(back=True) if a.dedupe else None
            out = []
            push = menu.add if menu is not None else (
                lambda w_, t_, k_, g_, wk_=None, sg_=(), lg_=(): out.append(Opt(w_, t_, k_, frozenset(g_), wk_, sg_, lg_)))
            pending = defaultdict(list)   # --board-stops hub: interchange -> rides out of it, joined after the loop
            # The finish (a seed, standing at the end at the deadline) boards nothing afterwards, so the ride that
            # ends the route needs no transfer: arriving at D is on time. Without this X's 14:05 Fargo arrival was
            # refused at a 14:05 deadline and the Nov 6 gate could never have found X (backward --track, Nov 7).
            mt_ = 0 if t >= D else MIN_TRANSFER
            # Where a ride may have dropped you: here, a footpath away, or (Nov 7) a footpath away on the far side
            # of a border walk-in point, the state taken on foot on the way. Forward walks Holmes at Loch Lomond ->
            # MS line -> Holmes at Millbranch as one chain; backward only had the out-and-back walk-in at the
            # boarding stop, so the backward --track of X lost Mississippi there and X could not be reached.
            walks_ = [(s_, 0, -1)] + [(j, w, -1) for j, w in R.foot.get(s_, ())]
            for v, w1 in R.foot.get(s_, ()):
                if not R.walk_collects(v): continue
                yv = int(R.state[v])
                if yv in collected: continue
                for j, w2 in R.foot.get(v, ()):
                    if j != s_ and j < R.first_virtual: walks_.append((j, w1 + w2, yv))
            for j, w, yw in walks_:
                t_ok = t - w
                times = arr_times.get(j)
                if not times: continue
                i = bisect.bisect_right(times, t_ok) - 1
                seen = set()
                while i >= 0 and times[i] >= t_ok - a.horizon * 3600:
                    k = arr_at[j][i]; i -= 1
                    key = R.ctrip[k]
                    if key in seen: continue
                    # same trip and same stop, or it pays the transfer (see the forward side)
                    if not (key == aboard and j == s_) and R.arr[k] > t_ok - mt_: continue
                    seen.add(key)
                    cs = trip_conns[key]
                    pos = int(conn_pos[k])
                    got ={int(R.state[j])} if R.state[j] >= 0 else set()
                    if yw >= 0: got.add(yw)
                    for n in range(pos, -1, -1):
                        kk = cs[n]
                        frm = int(R.cfrom[kk]); st_ = int(R.state[frm])
                        if st_ >= 0: got.add(st_)
                        bt = float(R.dep[kk])
                        if bt < T_min: break
                        # the forward alight rule, mirrored: a city trip is boarded where something can happen
                        if key in city_trip_key and st_ == R.state[j]:
                            if not board_l[frm]: continue
                            if HUB and not hop_target_l[frm]:
                                # an interchange: only as the second ride of a city journey from a hub
                                pending[frm].append((bt, key, frozenset(got), (cs[n], k),
                                                     (key, frm, s_, bt, t, None, (cs[n], k))))
                                continue
                        push(frm, bt, key, got, None, (cs[n], k))
                        for y2, w2 in walkin.get(frm, ()):
                            if y2 in got or y2 in collected: continue
                            if bt - 2 * w2 < T_min: continue
                            push(frm, bt - 2 * w2, key, got | {y2}, y2, (cs[n], k))
            # One transfer scan per interchange, latest ride out first. An earlier ride out of the same x whose
            # states are a subset of one already joined adds nothing: every first ride it could join is one the
            # later scan joined too, with the same boarding stop, time and trip, so only the path would differ.
            for x, reqs in pending.items():
                reqs.sort(key=lambda r_: -r_[0]); done_ = []
                for bt2, key2, got2, seg2, leg2 in reqs:
                    if any(got2 <= g_ for g_ in done_): continue
                    done_.append(got2)
                    transfer_in(x, bt2, key2, got2, seg2, leg2, collected, push)
            return menu.list() if menu is not None else out

        start_c = set()
        if R.state[st_stops[END_ST][0]] >= 0: start_c.add(END_ST)
        for ab_ in (a.skip or '').split(','):
            if ab_.strip(): start_c.add(R.state_names.index(inv[ab_.strip()]))
        ends = st_stops[END_ST]
        if a.end_stop:
            m_ = [i for i in ends if a.end_stop.lower() in R.stop_name[i].lower()]
            ends = [i for i in m_ if R.stop_name[i].lower() == a.end_stop.lower()] or m_
            if not ends: sys.exit(f'--end-stop {a.end_stop!r}: no stop of that name in {a.end}')
            print(f'  seeding at {len(ends)} stop(s) named {R.stop_name[ends[0]]!r}', flush=True)
        if a.skip: print(f'  not owed (--skip): {a.skip}; {N_STATES - len(start_c)} states to collect', flush=True)
        seeds = [(int(x), D) for x in ends]
        q = []; seq = [0]
        # Same split as best_first (Nov 5): pop-side tests in the main process, the menu and the table tests in
        # expand_b, which --jobs runs in forked workers; --save-queue / --resume-queue / --extend as forward.
        free_ = {'budget', 'nodes', 'extend', 'extend_step', 'save_queue', 'checkpoint', 'resume_queue', 'out',
                 'quad_workers', 'harvest', 'jobs', 'batch', 'front_dom'}   # front_dom drops only beaten nodes: exact
        sig_ =({k: v for k, v in sorted(vars(a).items()) if k not in free_}, PT.key if PT is not None else None)
        prev_el = 0.0
        if a.resume_queue:
            ck_ = pickle.load(open(a.resume_queue, 'rb'))
            if ck_['sig'] != sig_:
                diff_ = sorted(k for k in set(ck_['sig'][0]) | set(sig_[0]) if ck_['sig'][0].get(k) != sig_[0].get(k))
                sys.exit(f'--resume-queue {a.resume_queue}: written by a different search '
                         f'({", ".join(diff_) or "pair key / data"} differ); refusing to mix them')
            q = list(ck_['q']); heapq.heapify(q); seq[0] = ck_['seq']
            for s_, l_ in ck_['dom'].items(): dom_stop[s_] = list(l_)
            seen_nodes[0] = ck_['nodes']
            deepest[0], best[0], limit[0], deep_path[0] = ck_['deepest'], ck_['best'], ck_['limit'], ck_['deep_path']
            prev_el = ck_['elapsed']
            print(f'  resumed {len(q)} queued nodes from {a.resume_queue} ({prev_el / 3600:.1f} h of search before, '
                  f'{seen_nodes[0]} nodes, deepest {deepest[0]}/{NEED})', flush=True)
        else:
            for st0_, t0_ in seeds:
                heapq.heappush(q, (-(D - t0_) + a.credit * 3600 * len(start_c), D - t0_, seq[0], st0_, t0_,
                                   frozenset(start_c), None, ()))
                seq[0] += 1

        def save_queue(why):
            if not a.save_queue: return
            t0_ = time.time()
            ck_ = {'sig': sig_, 'q': list(q), 'seq': seq[0], 'dom': dict(dom_stop), 'nodes': seen_nodes[0],
                   'deepest': deepest[0], 'best': best[0], 'limit': limit[0], 'deep_path': deep_path[0],
                   'elapsed': prev_el + time.time() - t_run}
            tmp_ = a.save_queue + '.tmp'
            with open(tmp_, 'wb') as f_: pickle.dump(ck_, f_, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp_, a.save_queue)
            print(f'  [{time.time() - t_run:5.0f}s] queue saved ({why}): {len(ck_["q"])} nodes -> {a.save_queue} '
                  f'in {time.time() - t0_:.0f} s', flush=True)

        def pop_ok_b(it_):
            """Main process: finish test, depth record, limit and dominance. True when the node is to be expanded."""
            _f, spent, _, stop, t, collected, aboard, path = it_
            seen_nodes[0] += 1
            heartbeat(len(q))
            if spent > limit[0]: return False
            if len(collected) >= NEED:
                limit[0] = spent; best[0] = (spent, list(path), frozenset(collected))
                print(f'  [{time.time() - t_run:5.0f}s] FOUND {spent / 3600:.2f} h back to '
                      f'{R.stop_name[stop][:30]}, {len(collected)} states, {len(path)} rides', flush=True)
                return False
            if len(collected) > deepest[0]:
                deepest[0] = len(collected); deep_path[0] = (spent, list(path), frozenset(collected)); _save_deep()
                print(f'  [{time.time() - t_run:5.0f}s] {len(collected)}/{NEED} states, {spent / 3600:6.1f} h back, '
                      f'at {R.stop_name[stop][:28]}, {len(path)} rides, {seen_nodes[0]} nodes, '
                      f'{len(q)} in frontier', flush=True)
            mk = bits(collected)
            if dominated(stop, mk, spent, aboard): return False
            if a.foot_dom and foot_dominated(stop, mk, spent):
                foot_drops[0] += 1; return False
            remember(stop, mk, spent, aboard)
            return True

        _fw = {}; _fdelta = {}

        def _foot(s):
            d = _fw.get(s)
            if d is None: d = _fw[s] = {int(j): float(w) for j, w in R.foot.get(s, ())}
            return d

        def _delta(s1, s2, w12):
            """How much later than s1's node a node at s2 must be to cover it: the walk over plus MIN_TRANSFER for
            s1 itself (also covers staying aboard there), and for each stop s1 looks at on foot, s2's walk to it
            less s1's. inf when s2 does not reach one of them, or s1 sits next to a border point (handled apart)."""
            k = (s1, s2)
            v = _fdelta.get(k)
            if v is None:
                f1, f2 = _foot(s1), _foot(s2); v = w12 + MIN_TRANSFER
                for j, w1 in f1.items():
                    if j == s2: continue
                    w2 = f2.get(j)
                    if w2 is None: v = float('inf'); break
                    if w2 - w1 > v: v = w2 - w1
                _fdelta[k] = v
            return v

        def foot_dominated(stop, mask, spent):
            f1 = _foot(stop)
            for v_ in f1:     # a through-walk over a line it does not hold yet: a superset copy would not offer it
                if R.walk_collects(v_) and not (mask >> int(R.state[v_])) & 1: return False
            for s2, w12 in f1.items():
                ents = dom_stop.get(s2)
                if not ents: continue
                dl = None
                for m2, sp2, _ in ents:
                    if (m2 & mask) != mask: continue
                    if dl is None: dl = _delta(stop, s2, w12)
                    if dl == float('inf'): break
                    if sp2 + dl <= spent: return True
            return False

        mirror = PT is not None and NEED == N_STATES

        def expand_b(stop, t, aboard, collected, prefilter=None):
            """The rides into a node and the mirror-table tests on each: (children, stats), as expand forward.
            With the mirror tables the per-node still_collectable scan is not needed: a child owing one state is
            tested on the single-state mirror table, and two or more owed are covered by the pair table, whose
            entries are never looser than either state's own."""
            pk_ = tk_ = qk_ = 0; want_ = []
            if not mirror:
                owed = [y for y in range(N_STATES) if y not in collected]
                if not still_collectable(stop, t, owed, NEED - len(collected)):
                    return [], (0, 0, 0, False, [])
            opts = rides_into(stop, t, aboard, collected)
            if a.width < UNCAPPED:
                sort_opts(opts, collected, lambda o: len(o[3] - collected), t, back=True)
            kids = []
            for o in opts[:a.width]:
                frm, bt, trip, got, walk, seg = o[:6]
                new = collected | got
                if prefilter is not None and not prefilter(frm, new, trip, D - bt): continue
                if mirror and len(new) < NEED:
                    # could the owed states all have been collected before standing at frm at bt?
                    owed_ = [y for y in range(N_STATES) if y not in new]
                    if len(owed_) == 1:
                        if -bt > Lm[owed_[0], frm]: pk_ += 1; continue
                    elif PT.dead(frm, -bt, owed_): pk_ += 1; continue
                    elif TT is not None and len(owed_) >= 3 and TT.dead(frm, -bt, owed_): tk_ += 1; continue
                    elif QT is not None and len(owed_) >= 4:
                        if IN_WORKER[0]:
                            m_, miss_ = QT.margin_ro(frm, -bt, owed_); want_ += miss_
                        else:
                            m_ = QT.margin(frm, -bt, owed_)
                        if m_ < 0: qk_ += 1; continue
                kids.append((frm, bt, trip, new, o.legs or ((trip, frm, stop, bt, t, walk, seg),)))
            # one request per quad, not one per child that missed it: thousands of children a node ask for the
            # same few, and the duplicates were all pickled back to the main process
            return kids, (pk_, tk_, qk_, not opts, list(set(want_)))

        def prefilter(to, new, trip, sp_new):
            k2 = (to, new, trip)
            pv = dom.get(k2); qv = queued.get(k2)
            return not ((pv is not None and pv <= sp_new) or (qv is not None and qv <= sp_new))

        def take_b(it_, kids, st_):
            path = it_[7]
            pair_kills[0] += st_[0]; triple_kills[0] += st_[1]; quad_kills[0] += st_[2]
            for frm, bt, trip, new, legs in kids:
                new = CANON.setdefault(new, new)
                sp2 = D - bt
                if sp2 > limit[0] or not prefilter(frm, new, trip, sp2): continue
                queued[(frm, new, trip)] = sp2
                seq[0] += 1
                heapq.heappush(q, (sp2 - a.credit * 3600 * len(new), sp2, seq[0], frm, bt, new, trip, path + legs))

        if a.track:
            # --track, backward (Nov 7): walk the control's rides back from the end and say, per ride, whether
            # rides_into offers it and how each mirror bound scores the child. The gate only ever asked "found
            # or not"; this asks where the control would be lost, the way the forward --track does.
            import time_search as ts
            from time_search import Search
            d_ = pickle.load(open(a.track, 'rb'))
            st0_ = R.stop_name.index(d_['start'])
            if d_.get('legs'): legs_ = d_['legs']
            else:
                S_ = Search(R, st0_, d_['t0'], [], 1); ts.bind(R, st0_, d_['t0'], S_)
                _, legs_ = S_.evaluate(d_['order'])
            rides_ = [l for l in legs_ if l[0] == 'ride']
            print(f'\nreplaying {len(rides_)} rides of {a.track} backward from {R.stop_name[ends[0]]} at '
                  f'{R.fmt_time(D, ends[0])}; no start before {R.fmt_time(T_min, ends[0])}\n', flush=True)
            hr = lambda s: f'{s / 3600:+7.2f} h'
            stop_, t_, aboard_, coll_ = ends[0], D, None, frozenset(start_c)
            lost = 0
            for n_, r_ in enumerate(reversed(rides_)):
                _, trip_, b_, dep_, al_, arr_ = r_[:6]
                opts_ = rides_into(stop_, t_, aboard_, coll_)
                cand = [o for o in opts_ if o.trip == trip_ and int(o.stop) == int(b_)]
                tag = f'{len(rides_) - n_:2d} {R.stop_name[b_][:28]:28s} -> {R.stop_name[al_][:24]:24s}'
                if not cand:
                    near = [o for o in opts_ if o.trip == trip_]
                    # X's own got along the ride, to ask whether a later option at the same stop covers it
                    xg_ = set()
                    for kk in trip_conns.get(trip_, []):
                        if R.dep[kk] >= dep_ - 1 and R.arr[kk] <= arr_ + 1:
                            for s__ in (int(R.cfrom[kk]), int(R.cto[kk])):
                                if R.state[s__] >= 0: xg_.add(int(R.state[s__]))
                    dom_ = [o for o in opts_ if int(o.stop) == int(b_) and o.time >= dep_ and xg_ <= set(o.got)]
                    why_ = (f'dominated at its stop by a later option, {R.fmt_time(max(o.time for o in dom_), b_)}'
                            if dom_ else 'nothing at its stop covers it')
                    print(f'  {tag}  NOT OFFERED, {why_} ({len(opts_)} options; this trip offered at '
                          f'{len(near)} other boarding stops; node at {R.stop_name[stop_]} {R.fmt_time(t_, stop_)})')
                    lost += not dom_
                    got_ = set(); cs_ = trip_conns.get(trip_, [])
                    for kk in cs_:
                        if R.dep[kk] >= dep_ - 1 and R.arr[kk] <= arr_ + 1:
                            for s__ in (int(R.cfrom[kk]), int(R.cto[kk])):
                                if R.state[s__] >= 0: got_.add(int(R.state[s__]))
                    stop_, t_, aboard_, coll_ = int(b_), float(dep_), trip_, coll_ | frozenset(got_)
                    continue
                # follow the control itself: the option at its own departure (a walk-in variant moves the clock
                # back by the walk, and then the control's earlier rides no longer fit), else the latest plain one
                ex_ = [o for o in cand if abs(float(o.time) - float(dep_)) < 90]
                o_ = (max(ex_, key=lambda o: len(o.got)) if ex_ else
                      max(cand, key=lambda o: (o.walk is None, o.time)))
                new_ = coll_ | o_.got; bt_ = float(o_.time); frm_ = int(o_.stop)
                owed_ = [y for y in range(N_STATES) if y not in new_]
                ms = []
                if len(owed_) == 1: ms.append(('single', float(Lm[owed_[0], frm_]) + bt_))
                elif len(owed_) >= 2:
                    ms.append(('pair', PT.worst(frm_, -bt_, owed_)[0]))
                    if TT is not None and len(owed_) >= 3: ms.append(('triple', TT.margin(frm_, -bt_, owed_)))
                    if QT is not None and len(owed_) >= 4: ms.append(('quad', QT.margin(frm_, -bt_, owed_)))
                killed = [k for k, m in ms if m < 0]
                lost += bool(killed)
                print(f'  {tag}  rank {opts_.index(o_) + 1:5d}/{len(opts_):5d}  {len(new_):2d}/48  '
                      + '  '.join(f'{k} {hr(m)}' for k, m in ms) + ('   KILLED by ' + ','.join(killed) if killed else ''),
                      flush=True)
                stop_, t_, aboard_, coll_ = frm_, bt_, o_.trip, new_
            print(f'\nat the start: {len(coll_)}/48 held, {R.stop_name[stop_]} {R.fmt_time(t_, stop_)} '
                  f'(cutoff {R.fmt_time(T_min, stop_)}); {lost} ride(s) not offered or killed')
            sys.exit(5 if lost else 0)

        last_ck = [time.time()]; rounds_b = [0]
        pool_ = None
        if a.jobs > 1:
            import gc, multiprocessing as mp
            if 'fork' not in mp.get_all_start_methods(): sys.exit('--jobs needs fork (Linux/WSL)')
            _EXPAND[0] = expand_b
            gc.collect(); gc.freeze()
            pool_ = mp.get_context('fork').Pool(a.jobs, initializer=_worker_init, initargs=(512,))
            print(f'  --jobs {a.jobs}: backward expansion in forked workers, {a.jobs * a.batch} nodes a round', flush=True)
        while q:
            last_q[0] = q
            if over_budget(): break
            if a.save_queue and time.time() - last_ck[0] > a.checkpoint:
                save_queue('checkpoint'); last_ck[0] = time.time()
            if pool_ is not None:
                batch_ = []
                while q and len(batch_) < a.jobs * a.batch:
                    it_ = heapq.heappop(q)
                    if pop_ok_b(it_): batch_.append(it_)
                if batch_:
                    res_ = pool_.map(_expand_job, [(it[3], it[4], it[6], it[5]) for it in batch_],
                                     chunksize=max(1, len(batch_) // (4 * a.jobs)))
                    want_ = set()
                    if rounds_b[0] < 5:
                        rounds_b[0] += 1
                        print(f'  round {rounds_b[0]}: {len(batch_)} nodes, {sum(len(k_) for k_, _ in res_)} children, '
                              f'{sum(len(s_[4]) for _, s_ in res_)} quad requests, '
                              f'{sum(len(it_[5]) for it_ in batch_) / max(1, len(batch_)):.1f} states held', flush=True)
                    for it_, (kids, st_) in zip(batch_, res_):
                        take_b(it_, kids, st_); want_.update(st_[4])
                    if QT is not None: QT.want(want_)
            else:
                it_ = heapq.heappop(q)
                if not pop_ok_b(it_): continue
                kids, st_ = expand_b(it_[3], it_[4], it_[6], it_[5], prefilter)
                take_b(it_, kids, st_)
        if pool_ is not None: pool_.terminate()
        if len(q): save_queue('stopped with nodes queued')

    def route_record(path_, spent_, collected_, complete_, back_=False):
        """A chain in the shape everything downstream already reads.

        repair_probe and Search.evaluate want (start, t0, order); the search's own path is a list of legs.
        The first version of the stalled-chain writer emitted only the legs, so the pickle written for the
        repair test could not be read by the repair test: producer and consumer written an hour apart and
        never run against each other. `complete` still says whether this is a route or a chain that stalled,
        because a caller that cannot tell those apart will eventually treat one as the other.
        """
        legs_ = list(path_[::-1]) if back_ else list(path_)
        order_ = []

        def add_(st_):
            if st_ is not None and st_ >= 0 and st_ not in order_: order_.append(st_)

        for trip_, frm_, to_, bt_, at_, walk_, seg_ in legs_:
            # Every state the ride is actually in, not just the two it stops at. The search credits a state
            # when a ride passes through it, which is right, you are in it; deriving the order from
            # endpoints alone dropped the rest. A chain reporting 31 states wrote an order of 17, and
            # repair_probe then re-flew that 17-state ghost and offered back states the real chain already
            # held. The pass-through states are recoverable from the trip itself.
            add_(int(R.state[frm_]))
            # The ride is in every state it passes through, and `seg` says exactly which stretch it rode.
            # Two earlier versions got this wrong in the same direction, each time crediting too little:
            # first by taking only the two endpoint stops, then by walking the trip from the stop the leg
            # names, which a ride boarded after a walk never departs from. Connection indices have neither
            # problem, and unlike matching on stops they are still right on a trip that loops back through
            # a stop it has already visited.
            cs_ = trip_conns.get(trip_) if trip_ is not None else None
            if cs_ and seg_:
                bk_, ak_ = seg_
                i0, i1 = int(conn_pos[bk_]), int(conn_pos[ak_])
                if i0 > i1: i0, i1 = i1, i0
                for kk_ in cs_[i0:i1 + 1]:
                    add_(int(R.state[int(R.cfrom[kk_])])); add_(int(R.state[int(R.cto[kk_])]))
            add_(int(R.state[to_]))
            add_(walk_)
        st0_ = legs_[0][1] if legs_ else (START if START is not None else 0)
        t0_ = legs_[0][3] if legs_ else T0
        return dict(path=legs_, spent=spent_, collected=sorted(collected_), complete=complete_,
                    start=R.stop_name[st0_], t0=float(t0_), order=order_,
                    service_date=str(R.d0) if hasattr(R, 'd0') else None,
                    # which router the indices in `path` refer to: a result only verifies against its own
                    router=((os.environ.get('BUS48_ROUTER'), os.path.getmtime(os.environ['BUS48_ROUTER']))
                            if os.environ.get('BUS48_ROUTER') else None))

    if a.track and not back:   # backward replays inside backward_search
        import pickle as _pk
        import time_search as ts
        from time_search import Search
        d = _pk.load(open(a.track, 'rb'))
        st0 = R.stop_name.index(d['start'])
        if d.get('legs'):        # a control given as its rides (hfcyttec: the run's own flights and drives)
            legs = d['legs']
        elif d.get('path') and FLIGHTS:
            # A search result: replay its own path. Falling to the order evaluator replayed a different route,
            # a greedy re-evaluation of the state order (audit, Nov 7: cag_wide's leg 4 came back as another
            # flight). Claims are read off the node time: a flight left landside arrives at arr + 30 min.
            legs, d['claims'] = [], []
            for trip_, frm_, to_, t_node_, at_, walk_, seg_ in d['path']:
                kb_, ka_ = seg_
                legs.append(('ride', trip_, int(frm_), float(R.dep[kb_]), int(to_), float(at_)))
                landside_ = trip_ not in R.is_drive and abs(at_ - (float(R.arr[ka_]) + 1800)) < 1
                d['claims'].append([R.state_names[int(R.state[to_])]] if landside_ and R.state[to_] >= 0 else [])
        else:
            S = Search(R, st0, d['t0'], [], 1)
            ts.bind(R, st0, d['t0'], S)
            _, legs = S.evaluate(d['order'])
        rides = [l for l in legs if l[0] == 'ride']
        print(f'\nreplaying {len(rides)} rides of {a.track} through this search '
              f'(order {a.order}, width {a.width})\n', flush=True)
        # Honour --resume-at and --have as the search does: a block replay started with only the start stop's
        # state held, owed all 197, and alight_ok then rejected stops for far-away states (audit, Nov 7).
        if a.resume_at: d['t0'] = datetime.fromisoformat(a.resume_at).replace(tzinfo=ZoneInfo(a.tz)).timestamp()
        stop, t, aboard = st0, d['t0'], None
        gone = 0
        _ss = set()
        if R.state[st0] >= 0: _ss.add(int(R.state[st0]))
        _held_have = {R.state_names.index(inv[ab_.strip()]) for ab_ in (a.have or '').split(',') if ab_.strip()}
        _ss |= _held_have
        collected = frozenset(_ss)
        # the reference takes some states on foot (Mississippi at Holmes, Vermont at Hanover); those are walk
        # legs, and this replay follows rides, so read them off the route's own legs
        by_walk = {}
        for _l in legs:
            if _l[0] == 'walk' and R.walk_collects(_l[2]):
                by_walk.setdefault(_l[1], set()).add(int(R.state[_l[2]]))
        lost = 0
        tightest = [np.inf, '', np.inf, np.inf]
        lowest = [np.inf, np.inf, np.inf]   # pair, triple, quad: every margin, dead or not
        # The result-writing path has no gate of its own, and that is how be64aa9 shipped: a `far` field
        # added to the legs the search pushes but not to the ones it writes, so every `--out` raised
        # ValueError, with regress green and --track green. The replay is already walking real legs through
        # the real menu, so build the same leg tuples best_first pushes and hand them to route_record at the
        # end. The assertion is the one route_record exists to satisfy: the state order it derives is exactly
        # the set of states the chain was credited with. Only the options the menu actually returned go in,
        # so this measures the writer and not the replay's bookkeeping.
        rec_path = []; rec_got = set(_ss)
        if a.city_hop:
            # A run of consecutive city rides in the control is one --city-hop move, ending where the run ends
            # or at a stop the control walks a state line from. It is reproduced by a hop option to the same
            # stop arriving no later; trip identity cannot apply, since the hop picks its own rides. The tally
            # counts these groups as legs, so it is not comparable with a replay run without --city-hop.
            grp = []; i_ = 0
            while i_ < len(rides):
                l_ = rides[i_]
                if l_[1] in city_trip_key:
                    m_ = i_
                    while (m_ + 1 < len(rides) and rides[m_ + 1][1] in city_trip_key
                           and rides[m_][4] not in by_walk): m_ += 1
                    grp.append(tuple(l_[:4]) + (rides[m_][4], rides[m_][5], m_ - i_ + 1))
                    i_ = m_ + 1
                else:
                    grp.append(l_); i_ += 1
            print(f'  --city-hop: {len(rides)} control rides replay as {len(grp)} moves', flush=True)
            rides = grp
        for n, l in enumerate(rides, 1):
            _, trip, bs, bt, al, at = l[:6]
            hop_n = l[6] if len(l) > 6 else 0
            opts = rides_from(stop, t, aboard, collected)
            raw_opts = rides_from(stop, t, aboard, collected, raw=True) if a.dedupe else opts
            n_new = lambda o: len(o[3] - collected)
            sort_opts(opts, collected, n_new, t, goal=goal_first(stop, t, collected))
            # What rank would the pair margin have given this leg, over the WHOLE option list rather than a
            # head? Asked here and not in the search because here it is affordable: 40 nodes, so even
            # 17676 options at 30 us is half a second, against a search that has 40 ms a node.
            #
            # It is the experiment --rerank cannot run. Saint George is 21586th of 21638 under slack and
            # 21574th with the group key removed entirely, so no head small enough to price in the inner
            # loop reaches it, and re-ranking a head only ever reshuffles legs that were already inside the
            # width. The question worth answering first is whether the pair margin would promote the legs
            # slack buries at all. If it would not, the optimised version is not worth building.
            pair_rank = None; pair_margin = None
            if PT is not None and a.pairrank:
                owed_node = [y for y in range(N_STATES) if y not in collected]
                if len(owed_node) >= 2:
                    blocks = {}
                    common = None
                    scored = []
                    for o in opts:
                        s_ = int(o.stop)
                        b_ = blocks.get(s_)
                        if b_ is None: b_ = blocks[s_] = np.asarray(PT.P[s_])
                        oa = [y for y in owed_node if y not in o.got]
                        if len(oa) < 2:
                            w_ = np.inf
                        elif len(oa) == len(owed_node):
                            # the common case by far: a positioning ride leaves the owed set alone, so the
                            # submatrix is the same one for every such option at this stop
                            key_ = s_
                            w_ = common[key_] if common and key_ in common else None
                            if w_ is None:
                                w_ = float(b_[np.ix_(owed_node, owed_node)].min())
                                common = common or {}; common[key_] = w_
                        else:
                            w_ = float(b_[np.ix_(oa, oa)].min())
                        scored.append((w_ - (float(o.time) - PT.D), o))
                    order_ = sorted(range(len(scored)), key=lambda i: -scored[i][0])
                    pair_rank = next((i + 1 for i, j in enumerate(order_)
                                      if opts[j][0] == al and opts[j][2] == trip and opts[j].walk is None), None)
                    # The level as well as the rank, because the obvious fix is probably wrong. The
                    # control's Pasco leg sits at +1.9 h with the whole East still owed, so it takes a
                    # TIGHT move through the corridor the local agent measured as forced. A ranker that
                    # simply prefers a comfortable margin would steer away from it. Printing what the
                    # control took against the best that was on offer is how that gets caught here rather
                    # than after a night of running.
                    if pair_rank:
                        pair_margin = scored[order_[pair_rank - 1]][0], scored[order_[0]][0]
            # A control leg is a plain ride, so only a plain ride reproduces it. Before the walk field
            # existed a walk-in carried no trip and could never match here; now it carries the real one,
            # and without this the replay counts the ride-plus-detour variant as the same move. It showed
            # up as the tally rising from 30/40 to 31/40 on a refactor that was meant to change nothing,
            # which is the shape of a gate quietly getting easier to pass.
            # A hop group ending where the control walks a line is one move in the search, hop plus walk-in, so it
            # is matched as that; the walk's state is then credited by by_walk as for every other walk-in.
            _hw = by_walk.get(al, set())
            same = ((lambda o: bool(o.legs) and o[0] == al and (o.walk in _hw if _hw else o.walk is None)
                     and o[1] <= at + (2 * max((w for y_, w in walkin.get(al, ()) if y_ in _hw), default=0) if _hw else 0))
                    if hop_n else
                    (lambda o: o[0] == al and o[2] == trip and o.walk is None and not o.legs))
            if FLIGHTS and trip in R.is_drive:
                _blk = trip[1].split('|')[0]
                same = (lambda o, _b=_blk: o[0] == al and o[2] in R.is_drive and o[2][1].split('|')[0] == _b
                        and o[1] <= at)
            if FLIGHTS and d.get('claims') and trip not in R.is_drive:
                # a flight leg is matched with the same choice the run made there: claim, or connect airside
                _want = {R.state_names.index(c_) for c_ in d['claims'][n - 1]} - set(collected)
                _base = same
                same = lambda o, _b=_base, _w=_want: _b(o) and (bool(set(o[3]) - set(collected)) == bool(_w))
            rank = next((i + 1 for i, o in enumerate(opts) if same(o)), None)
            got = next((o[3] for o in opts if same(o)), frozenset())
            info = R.trip_info.get(trip, ('', ''))
            name = (info[1] or info[0])[:22]
            if rank is None and a.dedupe:
                # With dominance on, the menu is allowed to carry a different ride in place of the
                # control's, and the whole claim of the filter is that the substitute can do everything the
                # original could. So ask that, rather than asking for the original by name: a survivor at
                # the same stop, at least MIN_TRANSFER earlier, holding at least as many states, leaves
                # every later leg of the control available. Requiring trip identity would fail a menu that
                # is strictly better, which is how this gate read the Memphis leg as missing.
                want = next((o for o in raw_opts if same(o)), None)
                if want is not None:
                    cover = [(i + 1, o) for i, o in enumerate(opts)
                             if o[0] == al and o[1] + MIN_TRANSFER <= want[1] and (want[3] - collected) <= (o[3] - collected)]
                    if cover:
                        rank, (r_, sub) = cover[0][0], cover[0]
                        got = sub[3]
                        print(f'  leg {n:2d} {name:22s} -> {R.stop_name[al][:26]:26s} rank {rank:3d}/{len(opts):4d}'
                              f'  covered by an earlier ride at {R.fmt_time(sub[1], al)}'
                              + ('' if rank <= a.width else f'  <-- OUTSIDE --width {a.width}'), flush=True)
                        if rank > a.width: lost += 1
                        rec_path.append((sub[2], stop, sub[0], t, sub[1], sub.walk, sub.seg))
                        rec_got |= set(sub[3]) | ({sub.walk} if sub.walk is not None else set())
                        collected = collected | got | frozenset(by_walk.get(al, ()))
                        stop, t, aboard = al, at, trip
                        continue
            if rank is None:
                # why not: was the trip offered at all, and would getting off there have been allowed?
                offered = any(o[2] == trip and o.walk is None for o in opts)
                owed = [y for y in range(N_STATES) if y not in collected]
                ok = alight_ok(al, at, [y for y in owed if y != int(R.state[al])])
                bad = [ab(y) for y in owed if y != int(R.state[al]) and L is not None and at > L[y][al]]
                why = (('alight_ok rejected the stop; no longer collectable from there: ' + ' '.join(bad)) if not ok else
                       'trip offered but not to this stop' if offered else
                       'trip offered nowhere allowed, or not reachable from here')
                print(f'  leg {n:2d} {name:22s} -> {R.stop_name[al][:26]:26s} MISSING: {why}', flush=True)
                # Dominance may legitimately substitute a different ride to the same stop, and this gate
                # matches on trip identity, so say what did survive there and whether it actually covers
                # the control's ride. A survivor arriving at least MIN_TRANSFER earlier holding at least as
                # many states can do anything the control's ride could do next; anything else is a real loss.
                here = [o for o in opts if o[0] == al]
                print(f'         {len(here)} survivor(s) reach that stop; control wanted {R.fmt_time(at, al)}'
                      f' +{" ".join(ab(x) for x in sorted(got - collected)) or "-"}', flush=True)
                for o in sorted(here, key=lambda o: o[1])[:4]:
                    cov = (o[1] + MIN_TRANSFER <= at) and (got - collected) <= (o[3] - collected)
                    print(f'           {R.fmt_time(o[1], al)} +'
                          f'{" ".join(ab(x) for x in sorted(o[3] - collected)) or "-"}'
                          f'  {"covers it" if cov else "does NOT cover it"}', flush=True)
                lost += 1; gone += 1
            else:
                # --hop-slots: the best city hops beyond --width are kept too, so a hop counts as reachable if it is
                # within that many of the hops ranked below the cut.
                hrank = (sum(1 for o in opts[a.width:rank] if o.legs) if rank > a.width and opts[rank - 1].legs else None)
                inside = rank <= a.width or (hrank is not None and hrank <= a.hop_slots)
                flag = ('' if rank <= a.width else f'  hop slot {hrank}/{a.hop_slots}' if inside else
                        f'  <-- OUTSIDE --width {a.width}' + (f' (hop {hrank} below the cut)' if hrank else ''))
                # Rank within the leg's own group as well as overall. The sort puts every ride that
                # collects a state ahead of every ride that collects none, so a positioning leg's overall
                # rank is mostly the size of the group in front of it and says nothing about how badly it is
                # ranked. The group rank is the number that decides what to do about it: if the control's
                # positioning rides sit near the front of their own group, widening the cut or reserving a
                # few slots reaches them; if they are buried inside it, no reserve is enough and the way
                # positioning rides are ranked against each other has to change.
                mine = n_new(opts[rank - 1]) == 0
                peers = [o for o in opts if (n_new(o) == 0) == mine]
                grank = next((i + 1 for i, o in enumerate(peers) if same(o)), None)
                kind = 'positioning' if mine else 'collecting'
                print(f'  leg {n:2d} {name:22s} -> {R.stop_name[al][:26]:26s} rank {rank:3d}/{len(opts):4d}'
                      f'  +{" ".join(ab(x) for x in sorted(got - collected)) or "-"}{flag}', flush=True)
                print(f'         {kind:11s} {grank}/{len(peers)} within its own group'
                      + (f'; pair margin would rank it {pair_rank}/{len(opts)}'
                         + ('  BETTER' if pair_rank < rank else '  worse' if pair_rank > rank else '  same')
                         + (f', leaves {pair_margin[0] / 3600:+.1f} h vs best on offer '
                            f'{pair_margin[1] / 3600:+.1f} h' if pair_margin else '')
                         if pair_rank else ''), flush=True)
                if a.anatomy: anatomy(opts, al, trip, n_new)
                if not inside: lost += 1
                o_ = opts[rank - 1]
                if o_.legs: rec_path.extend(o_.legs)
                else: rec_path.append((o_[2], stop, o_[0], t, o_[1], o_.walk, o_.seg))
                rec_got |= set(o_[3]) | ({o_.walk} if o_.walk is not None else set())
            collected = collected | got | frozenset(by_walk.get(al, ()))
            # flights: the node's time is the option's (a claim alight is ready CLAIM_EXTRA after landing)
            if FLIGHTS and rank is not None: at = float(opts[rank - 1][1])
            stop, t, aboard = al, at, trip
            # The prune has to be gated by the control like everything else in the search, and the search
            # sites live in best_first, which --track never reaches. So test the control's own nodes here: a
            # pruning rule that kills a node of the 237 route is not a prune, it is a bug, and it would
            # otherwise only show up as a long run that quietly finds nothing.
            if PT is not None:
                owed_ = [y for y in range(N_STATES) if y not in collected]
                if len(owed_) >= 2:
                    m_, y_, z_ = PT.worst(int(stop), float(t), owed_)
                    lowest[0] = min(lowest[0], m_)
                    if m_ < 0:
                        print(f'         PAIR-DEAD after this leg: {ab(y_)} & {ab(z_)} miss by '
                              f'{-m_ / 3600:.1f} h', flush=True)
                        pair_kills[0] += 1
                    elif m_ < tightest[0]:
                        tightest[0] = m_; tightest[1] = f'leg {n} {R.stop_name[stop][:24]} {ab(y_)}&{ab(z_)}'
                    # Ungated here on purpose: the search only tests under --triple-gate, the gate tests every node.
                    if TT is not None and len(owed_) >= 3:
                        tm_ = TT.margin(int(stop), float(t), owed_)
                        lowest[1] = min(lowest[1], tm_)
                        if tm_ < 0:
                            print(f'         TRIPLE-DEAD after this leg: misses by {-tm_ / 3600:.1f} h', flush=True)
                            triple_kills[0] += 1
                        elif tm_ < tightest[2]:
                            tightest[2] = tm_
                    if QT is not None and len(owed_) >= 4:
                        qm_ = QT.margin(int(stop), float(t), owed_, wait=True)
                        lowest[2] = min(lowest[2], qm_)
                        if qm_ < 0:
                            print(f'         QUAD-DEAD after this leg: misses by {-qm_ / 3600:.1f} h', flush=True)
                            quad_kills[0] += 1
                        elif qm_ < tightest[3]:
                            tightest[3] = qm_
        if PT is not None:
            print(f'\npair test against the control: {pair_kills[0]} of its {len(rides)} nodes killed; '
                  f'tightest margin {tightest[0] / 3600:+.2f} h ({tightest[1]})', flush=True)
            if TT is not None:
                print(f'triple test against the control: {triple_kills[0]} killed; tightest margin '
                      f'{tightest[2] / 3600:+.2f} h; {TT.scans} scans', flush=True)
                TT.save()
            if QT is not None:
                print(f'quad test against the control: {quad_kills[0]} killed; tightest margin '
                      f'{tightest[3] / 3600:+.2f} h; {QT.scans} scans', flush=True)
                QT.close()
            # No kill is allowed, at any deadline. Do not relax this where the control misses the deadline: a margin
            # is how late the node is against the latest departure that still finishes, not how late the finish is,
            # and on a timetable a one minute miss becomes a whole service interval (Oct 31, X at 14:27 against its
            # own 14:28: every bound put Memphis at -23.8 h, the next day's connection, and all three were right).
            # So gate at a deadline the control meets, and run a proof with --by just above it and --target below.
            floor_ = 0.0
            if min(lowest) < floor_:
                print('FAIL: the pair/triple/quad prune kills the control. It is not a prune, it is a bug.', flush=True)
                sys.exit(1)
        if rec_path:
            rec = route_record(rec_path, rec_path[-1][4] - rec_path[0][3], rec_got, False)
            miss = sorted(set(rec_got) - set(rec['order']) - _held_have); extra = sorted(set(rec['order']) - set(rec_got))
            print(f'\nrecord round-trip over {len(rec_path)} real legs: collected {len(rec_got)} | '
                  f'order {len(rec["order"])}'
                  + ('  MATCH' if not miss and not extra else
                     '  dropped ' + ' '.join(ab(y) for y in miss) + '  invented ' + ' '.join(ab(y) for y in extra)),
                  flush=True)
            try:
                pickle.dumps(rec)
            except Exception as e:
                print(f'FAIL: route_record output is not picklable, so every --out would raise: {e}', flush=True)
                sys.exit(1)
            if miss or extra:
                print('FAIL: the written record does not agree with what the chain was credited with. The '
                      'search proposes, the router disposes, and the writer must not lose the argument.',
                      flush=True)
                sys.exit(1)
        print(f'\n{len(rides) - lost}/{len(rides)} rides reproducible within --width {a.width}; '
              f'{len(collected)}/{N_STATES} states collected along the way')
        if lost == 0: print('the control replays end to end: every ride it takes is on the menu and inside the width.')
        if gone:
            print(f'FAIL: {gone} of the control\'s rides are not on the menu at all. A leg below --width is '
                  f'fine, backtracking reaches it; a leg missing is a bug in the search.')
            sys.exit(1)
        return

    def best_first(start_stop, t_start, start_collected):
        """Expand the most promising node in the whole frontier, not the deepest.

        Depth-first commits to its first guess: ordered by hours per new state it dives to 21 states having
        spent 141 of its 238 h, which cannot finish, and then has to climb out of that subtree before trying
        anything else. Ten minutes is nowhere near enough. Best-first keeps every node it has reached and
        always grows the one that looks closest to done, so a bad opening costs one expansion instead of the
        whole budget. Pruning and dominance are unchanged and still exact."""
        import heapq

        class LQ:
            """--frontier depth: one heap per number of states collected, expanded round-robin across the
            non-empty layers. A single score has to trade fewer states against more time left, and X's middle
            (12-17 states on the Chief and the Gulf) loses that trade at every --slack-weight measured (Oct 12:
            86-99% back at 0.25, 58-88% at 0.5). Within one layer the state count is equal, so the key only
            has to say which chain is earliest and roomiest."""
            def __init__(s, items=()):
                s.h = {}; s.n = 0; s.cur = -1; s.left = 0
                for it in items: s.push(it)
            def push(s, it):
                heapq.heappush(s.h.setdefault(len(it[5]), []), it); s.n += 1
            def pop(s):
                # --depth-bias B: the deepest live layer gets 1 + B pops per turn, the shallowest 1, linear in
                # between. Every layer still gets a turn every cycle, so nothing is starved; a chain that is
                # nearly done just stops waiting behind thirty-odd shallower layers for each step (Oct 19: the
                # pair-k run sat at 40/48 for 12 min with one pop in ~38 going to that layer).
                if s.left > 0 and s.h.get(s.cur):
                    s.left -= 1; s.n -= 1
                    return heapq.heappop(s.h[s.cur])
                ks = sorted(k for k, v in s.h.items() if v)
                nxt = [k for k in ks if k > s.cur]
                s.cur = nxt[0] if nxt else ks[0]; s.n -= 1
                if a.depth_bias > 0 and len(ks) > 1:
                    s.left = int(round(a.depth_bias * (s.cur - ks[0]) / (ks[-1] - ks[0])))
                return heapq.heappop(s.h[s.cur])
            def __len__(s): return s.n
            def __iter__(s): return (it for v in s.h.values() for it in v)

        layered = a.frontier == 'depth'
        q = LQ() if layered else []; seq = [0]
        def qpush(it):
            if layered: q.push(it)
            else: heapq.heappush(q, it)
        def qpop():
            return q.pop() if layered else heapq.heappop(q)
        _owed_memo = {}
        def owed_of(col_):
            """The owed states as a tuple, cached by the collected set (Nov 29: rebuilt per candidate before)."""
            o_ = _owed_memo.get(col_)
            if o_ is None:
                o_ = _owed_memo[col_] = tuple(y for y in range(N_STATES) if y not in col_)
            return o_
        def room2(stop_, t_, col_):
            """(exact margin, key). The margin is the tightest owed pair and is the only thing that prunes.
            The key is the mean of the --pair-k tightest pairs (k=1: the margin itself). Measured Oct 19 on the
            saved frontier (key_probe.py): at Jacksonville, layer 17, X had 1093 of 5952 ahead under the margin
            and 45 under the mean of the 10 tightest. The ones ahead were Sheridan-then-east chains that reach 17
            states 21 h cheaper and still owe the whole Gulf and Southwest; any one pair of that is in reach, ten
            of them are not."""
            if a.key == 'pair' and PT is not None:
                ow_ = owed_of(col_)
                if len(ow_) >= 2:
                    if a.pair_k <= 1:
                        m_ = PT.worst(int(stop_), float(t_), ow_)[0]; k_ = m_
                    else:
                        m_, k_ = PT.worst_and_mean(int(stop_), float(t_), ow_, a.pair_k)
                    if GT is not None:            # the tightest owed hinge group, as a whole: prunes and ranks
                        g_ = GT.margin(int(stop_), float(t_), col_)[0]
                        m_, k_ = min(m_, g_), min(k_, g_)
                    return m_, k_
            s_ = node_slack(stop_, t_, col_); return s_, s_
        def room(stop_, t_, col_):
            return room2(stop_, t_, col_)[1]
        def pri(spent, n, stop_=None, t_=None, col_=None, room_=None):
            # In depth mode n is the layer, so the credit term is a constant inside it and is left out.
            p_ = spent - (0 if layered else a.credit * 3600 * n)
            if a.frontier in ('slack', 'depth') and L is not None and stop_ is not None:
                p_ -= a.slack_weight * (room_ if room_ is not None else room(stop_, t_, col_))
            if OW is not None and col_ is not None:
                p_ += a.owed_cost * (OW_TOT - sum(OW[c_] for c_ in col_))
            return p_
        pri_fn[0] = pri
        # The root goes through the same test as every other push. It will not be dead, but "every node in
        # the frontier was tested" is the invariant the sweep's zero is supposed to prove, and an exception
        # carved out for one node makes that zero mean something slightly weaker than it reads.
        if a.pairs == 'push' and pair_dead(start_stop, t_start, start_collected):
            print('  the start is already jointly dead, which is a statement about the deadline, not the '
                  'search', flush=True)
            return
        # The flags that decide what the frontier holds and how it is ordered. Run length, output and worker counts
        # can change between a run and its resume; anything else would mix two different searches in one queue.
        free_ = {'budget', 'nodes', 'extend', 'extend_step', 'save_queue', 'checkpoint', 'resume_queue', 'out',
                 'quad_workers', 'harvest', 'jobs', 'batch', 'front_dom'}   # front_dom drops only beaten nodes: exact
        sig_ =({k: v for k, v in sorted(vars(a).items()) if k not in free_}, PT.key if PT is not None else None)
        prev_el = 0.0
        if a.resume_queue:
            ck_ = pickle.load(open(a.resume_queue, 'rb'))
            if ck_['sig'] != sig_:
                diff_ = sorted(k for k in set(ck_['sig'][0]) | set(sig_[0]) if ck_['sig'][0].get(k) != sig_[0].get(k))
                sys.exit(f'--resume-queue {a.resume_queue}: written by a different search '
                         f'({", ".join(diff_) or "pair key / data"} differ); refusing to mix them')
            for it in ck_['q']: qpush(it)
            if layered: q.cur = ck_['cur']
            seq[0] = ck_['seq']
            for s_, l_ in ck_['dom'].items(): dom_stop[s_] = [e if len(e) == 3 else (*e, None) for e in l_]
            seen_nodes[0] = ck_['nodes']
            deepest[0], best[0], limit[0], deep_path[0] = ck_['deepest'], ck_['best'], ck_['limit'], ck_['deep_path']
            prev_el = ck_['elapsed']
            print(f'  resumed {len(q)} queued nodes from {a.resume_queue} ({prev_el / 3600:.1f} h of search before, '
                  f'{seen_nodes[0]} nodes, deepest {deepest[0]}/{NEED})', flush=True)
        else:
            qpush((pri(t_start - T0, len(start_collected), start_stop, t_start, start_collected), t_start - T0, 0, start_stop, t_start,
                   start_collected, None, ()))

        def save_queue(why):
            """Write the frontier and everything a resume needs, atomically (tmp then rename), so a kill mid-write
            leaves the previous checkpoint intact."""
            if not a.save_queue: return
            t0_ = time.time()
            ck_ = {'sig': sig_, 'q': list(q), 'cur': q.cur if layered else None, 'seq': seq[0],
                   'dom': dict(dom_stop), 'nodes': seen_nodes[0], 'deepest': deepest[0], 'best': best[0],
                   'limit': limit[0], 'deep_path': deep_path[0], 'elapsed': prev_el + time.time() - t_run}
            tmp_ = a.save_queue + '.tmp'
            with open(tmp_, 'wb') as f_: pickle.dump(ck_, f_, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp_, a.save_queue)
            print(f'  [{time.time() - t_run:5.0f}s] queue saved ({why}): {len(ck_["q"])} nodes -> {a.save_queue} '
                  f'in {time.time() - t0_:.0f} s', flush=True)
        def pop_ok(it_):
            """The pop-side half of a node: finish tests, depth record, deadline and dominance. True when the node
            is to be expanded. Runs in the main process only (it reads and writes the shared run state)."""
            _f, spent, sq_, stop, t, collected, aboard, path = it_
            if TE is not None and sq_ not in tour_scored and NEED - len(collected) >= 2:
                # Score once, at pop. The shortfall only ever raises a key, so a node whose shortfall is zero was
                # already in its right place and goes on; one that has to move goes back and is scored no more.
                tour_scored.add(sq_)
                short_ = TE.estimate(int(stop), (y for y in range(N_STATES) if y not in collected)) - (D - t)
                if short_ > 0:
                    tour_moved[0] += 1
                    qpush((_f + a.tour * min(short_, 1e7),) + it_[1:])
                    return False
            seen_nodes[0] += 1
            heartbeat(len(q))
            if spent > limit[0]: return False
            # Collecting every state is not the same as finishing. With an end given, the deadline tables
            # prune the whole way on the assumption the chain still has to reach it, so accepting a chain
            # that is standing somewhere else contradicts the pruning that got it there.
            if len(collected) >= NEED and (END_ST is None or int(R.state[stop]) == END_ST):
                new_ = best[0] is None or spent < best[0][0]
                if new_: best[0] = (spent, list(path), frozenset(collected))
                limit[0] = max(spent, FLOOR) if FLOOR else spent
                if FLOOR:
                    k_ = tuple(l[0] for l in path)
                    if spent <= FLOOR and k_ not in alt_keys and len(alts) < KEEP:
                        alt_keys.add(k_); alts.append((spent, list(path), frozenset(collected))); new_ = True
                if new_:   # a repeat (or an alt past HF_KEEP) prints nothing, so the stall stop still sees quiet
                    print(f'  [{time.time() - t_run:5.0f}s] FOUND {spent / 3600:.2f} h, {len(collected)} states, '
                          f'{len(path)} rides' + (f' (alt {len(alts)})' if FLOOR else ''), flush=True)
                return False
            # Finishing on foot over the end state's line, one way (Oct 20). A walk-in is modelled out and back to
            # the stop, so a chain whose last state is the end state collected it but never stood in it, and the
            # test above could not fire: every route ending like X (Fargo, walk to the Moorhead line) was
            # unfinishable. When the end state is all that is owed, the walk out is the finish.
            if END_ST is not None and len(collected) == NEED - 1 and END_ST not in collected:
                for y_, w_ in walkin.get(stop, ()):
                    if y_ != END_ST: continue
                    tf = t + w_
                    if tf - T0 <= limit[0] and (L is None or tf <= D):
                        j_ = walkin_to[(stop, y_)]
                        limit[0] = tf - T0
                        best[0] = (tf - T0, list(path) + [(None, stop, j_, t, tf, y_, None)], frozenset(collected | {y_}))   # trip None: on foot
                        print(f'  [{time.time() - t_run:5.0f}s] FOUND {(tf - T0) / 3600:.2f} h, {NEED} states, '
                              f'{len(path)} rides + the walk over the {ab(END_ST)} line from {R.stop_name[stop][:28]}',
                              flush=True)
            if len(collected) > deepest[0]:
                deepest[0] = len(collected); deep_path[0] = (spent, list(path), frozenset(collected)); _save_deep()
                print(f'  [{time.time() - t_run:5.0f}s] {len(collected)}/{NEED} states, {spent / 3600:6.1f} h spent, '
                      f'at {R.stop_name[stop][:28]}, {len(path)} rides, {seen_nodes[0]} nodes, '
                      f'{len(q)} in frontier; owes {owes(collected)}', flush=True)
            # Only the end test here. The owed-state kill dfs runs at pop is already enforced at push:
            # rides_from accepts an alight only when `at <= cap[to]`, and cap is the minimum over owed
            # states of L[y][to] clamped by L_end. L never changes and a queued node never moves, so
            # anything that passed at push passes at pop. That was worth measuring rather than assuming, and
            # the counter said 0 of 13404 pops: the check was redundant and is gone.
            if L is not None and t > L_end[stop]: return False
            if a.pairs == 'pop' and pair_dead(stop, t, collected): return False
            mk = bits(collected)
            if dominated(stop, mk, spent, aboard): return False
            remember(stop, mk, spent, aboard)
            if a.front_dom != 'off':
                k3 = (stop, collected); e_ = dom_eq.get(k3)
                if e_ is None or spent < e_: dom_eq[k3] = spent
            if SPLIT is not None and t >= SPLIT:
                # A label, not a node: the head ends here and a backward half picks up. Recorded after the
                # dominance test, so for one (stop, states) only the earliest arrival is kept.
                harvest.append((int(stop), float(t), int(mk), path))
                return False
            return True

        def expand(stop, t, aboard, collected, prefilter=None):
            """The menu out of a node and the table tests on each move: (children, stats). Reads only tables and the
            router, so --jobs runs it in forked workers. prefilter(to, new, trip, sp) -> False drops a move before its
            table tests (the serial path passes the push-side dominance check; main re-checks either way).
            Each child is (to, at, trip, new, legs, key room); stats are (pair, triple, quad kills, dead end, quads
            this node wanted but no worker has built yet)."""
            dead_ = False; pk_ = tk_ = qk_ = 0; want_ = []
            goal = goal_first(stop, t, collected)
            if CM is not None:
                opts = menu_c(stop, t, aboard, collected, goal)
                if a.menu == 'check':
                    ref = rides_from(stop, t, aboard, collected)
                    sort_opts(ref, collected, lambda o: len(o[3] - collected), t, goal=goal)
                    ref = ref[:a.width] + [o_ for o_ in ref[a.width:] if o_.legs][:a.hop_slots]
                    if [tuple(x) for x in ref] != [tuple(x) for x in opts]:
                        print(f'  MENU MISMATCH at node {seen_nodes[0]} ({R.stop_name[stop]}, {len(collected)} states):')
                        for x_, y_ in zip(ref, opts + [None] * len(ref)): print('    py', tuple(x_), '\n    c ', y_)
                        sys.exit(4)
                    menu_checked[0] += 1
            else:
                opts = rides_from(stop, t, aboard, collected)
                n_new = lambda o: len(o[3] - collected)
                sort_opts(opts, collected, n_new, t, goal=goal)
            if not opts:
                # Nothing out of here survives the deadline tables: a kill spot. Where chains run out of moves is
                # the question the exit census cannot answer, since it only lists what is still alive.
                dead_ = True
            kids = []
            for o in opts[:a.width] + [o_ for o_ in opts[a.width:] if o_.legs][:a.hop_slots]:
                to, at, trip, got, walk, seg = o[:6]
                new = collected | got
                if prefilter is not None and not prefilter(to, new, trip, at - T0): continue
                rm_ = None
                if a.key == 'pair' and PT is not None and a.pairs == 'push':
                    mg_, rm_ = room2(to, at, new)
                    if GT is not None and a.burn:
                        rm_ = rm_ - a.burn * GT.burn(int(stop), float(t), collected, int(to), new)
                    if mg_ < 0 and N_STATES - len(new) >= 2:
                        pk_ += 1; continue
                    if (TT is not None and mg_ < a.triple_gate * 3600 and N_STATES - len(new) >= 3
                            and TT.dead(to, at, [y for y in range(N_STATES) if y not in new])):
                        tk_ += 1; continue
                    if QT is not None and mg_ < a.quad_gate * 3600 and N_STATES - len(new) >= 4:
                        ow_ = [y for y in range(N_STATES) if y not in new]
                        if IN_WORKER[0]:
                            m_, miss_ = QT.margin_ro(to, at, ow_); want_ += miss_
                        else:
                            m_ = QT.margin(to, at, ow_)
                        if m_ < 0:
                            qk_ += 1; continue
                elif a.pairs == 'push' and pair_dead(to, at, new): continue
                kids.append((to, at, trip, new, o.legs or ((trip, stop, to, t, at, walk, seg),), rm_))
            return kids, (pk_, tk_, qk_, dead_, want_)

        def prefilter(to, new, trip, sp_new):
            k2 = (to, new, trip)
            pv = dom.get(k2); qv = queued.get(k2)
            return not ((pv is not None and pv <= sp_new) or (qv is not None and qv <= sp_new))

        def take(it_, kids, st_):
            """Main process: count, then push each child that is not dominated by now. Dominance when queuing, not
            only when popped: many queued nodes share a stop, a set of states and a boarded trip, and only the
            earliest of those can ever matter."""
            _f, spent, sq_, stop, t, collected, aboard, path = it_
            pair_kills[0] += st_[0]; triple_kills[0] += st_[1]; quad_kills[0] += st_[2]
            if st_[3]:
                # Nothing out of here survives the deadline tables: a kill spot. Where chains run out of moves is
                # the question the exit census cannot answer, since it only lists what is still alive.
                de = dead_end[stop]; de[0] += 1; de[1] += len(collected) >= 25; de[2] = max(de[2], len(collected))
            for to, at, trip, new, legs, rm_ in kids:
                new = CANON.setdefault(new, new)
                sp_new = at - T0
                if not prefilter(to, new, trip, sp_new): continue
                if a.front_dom != 'off':
                    # The same stop and the same states, there MIN_TRANSFER earlier, on any trip: one dict lookup.
                    # (The full superset scan here cost more than half the node rate at hub airports, Nov 10; the
                    # sweep does that part in bulk.) An expanded one: pop_ok would reject this child, and _beats is
                    # transitive, so it stays beaten whatever replaces that label.
                    k3 = (to, new)
                    e_ = dom_eq.get(k3)
                    if e_ is not None and e_ + MIN_TRANSFER <= sp_new:
                        front_drops[0] += 1; continue
                    if a.front_dom == 'all':
                        # A queued one: it is expanded, or dies on a test this later copy fails too (the limit, the
                        # end deadline, a label that beats both), so the copy can add nothing.
                        e_ = queued_eq.get(k3)
                        if e_ is not None and e_ + MIN_TRANSFER <= sp_new:
                            front_drops[3] += 1; continue
                        if e_ is None or sp_new < e_: queued_eq[k3] = sp_new
                queued[(to, new, trip)] = sp_new
                seq[0] += 1
                qpush((pri(at - T0, len(new), to, at, new, rm_), at - T0, seq[0], to, at, new, trip, path + legs))

        last_ck = [time.time()]
        pool_ = None
        if a.jobs > 1:
            import gc, multiprocessing as mp
            if 'fork' not in mp.get_all_start_methods(): sys.exit('--jobs needs fork (Linux/WSL)')
            if a.menu == 'check' or TE is not None: sys.exit('--jobs: not with --menu check or --tour')
            _EXPAND[0] = expand
            gc.collect(); gc.freeze()       # keep the router's objects out of the workers' copy-on-write
            pool_ = mp.get_context('fork').Pool(a.jobs, initializer=_worker_init, initargs=(512,))
            print(f'  --jobs {a.jobs}: expansion in forked workers, {a.jobs * a.batch} nodes a round', flush=True)
        while q:
            last_q[0] = q
            if over_budget(): break
            if a.save_queue and time.time() - last_ck[0] > a.checkpoint:
                save_queue('checkpoint'); last_ck[0] = time.time()
            if pool_ is not None:
                batch_ = []
                while q and len(batch_) < a.jobs * a.batch:
                    it_ = qpop()
                    if pop_ok(it_): batch_.append(it_)
                if batch_:
                    res_ = pool_.map(_expand_job, [(it[3], it[4], it[6], it[5]) for it in batch_],
                                     chunksize=max(1, len(batch_) // (4 * a.jobs)))
                    want_ = set()
                    for it_, (kids, st_) in zip(batch_, res_):
                        take(it_, kids, st_); want_.update(st_[4])
                    if QT is not None: QT.want(want_)
            else:
                it_ = qpop()
                if not pop_ok(it_): continue
                _f, spent, sq_, stop, t, collected, aboard, path = it_
                kids, st_ = expand(stop, t, aboard, collected, prefilter)
                take(it_, kids, st_)
            # --front-dom all: the dominance sweep also runs each time the frontier has doubled since the last one,
            # not only at the cap. Most beaten nodes were queued BEFORE the node that beats them was expanded, so
            # nothing at push can catch them, and at the cap the frontier is already 85% of them (Nov 10).
            full_ = len(q) > a.queue
            if full_ or (a.front_dom == 'all' and len(q) > next_dom[0]):
                # Drop only what is provably dead: a node whose clock has passed the limit, or passed the
                # latest it could still collect something it owes. Both are facts. The old rule kept the best
                # half by hours per state, which is the same relative ranking that orders the frontier, and
                # relative pruning is exactly what loses a route that looks inefficient for a long stretch
                # before it pays off. That is the mistake the beam made; it should not come back as a memory
                # detail. If the sweep frees nothing the frontier is genuinely all live, so say so and stop
                # rather than quietly discard a branch that might have been the answer.
                before = len(q)
                alive = []
                swept_pairs = 0
                if not full_: alive = list(q)          # a dominance-only sweep: the deadline tests ran at push
                for it in (q if full_ else ()):
                    _f2, sp2, sq2, st2, t2, col2, ab2, pa2 = it
                    if sp2 > limit[0]: continue
                    if L is not None:
                        if t2 > L_end[st2]: continue
                        cl = L[:, st2]
                        if any(t2 > cl[y] for y in range(N_STATES) if y not in col2): continue
                    # The pair test is a fact about this node too, so the sweep may use it. With --pairs push
                    # nothing here can fail it and this number should read 0; if it does not, a node entered
                    # the frontier without being tested and that is the bug, not the sweep.
                    if PT is not None and a.pairs != 'report':
                        owed2 = [y for y in range(N_STATES) if y not in col2]
                        if len(owed2) >= 2 and PT.dead(int(st2), float(t2), owed2):
                            swept_pairs += 1
                            continue
                    alive.append(it)
                # Only when the test above actually ran. Under --pairs report it is skipped, and printing
                # "0 of N were jointly dead pairs" there is a clean bill of health from a check that never
                # happened. 448d830 fixed exactly this shape for the end-of-run line and missed this one.
                if full_ and PT is not None and a.pairs != 'report':
                    print(f'  sweep: {swept_pairs} of {before} were jointly dead pairs', flush=True)
                if a.front_dom == 'all':
                    # Dominance is a fact about a queued node too. Per stop, earliest first: drop a node an expanded
                    # node beats (it would die at pop), then one an earlier queued survivor beats. The survivor stays
                    # in the frontier and _beats is transitive, so whatever the dropped node could reach is still
                    # reachable. Equal nodes: the first in (time, seq) order is the one kept.
                    t_dom = time.time(); by_st = defaultdict(list)
                    for it in alive: by_st[it[3]].append(it)
                    alive = []; nA_ = nB_ = 0
                    NW_ = (N_STATES + 63) // 64; M64_ = (1 << 64) - 1
                    for st2, lst_ in by_st.items():
                        lst_.sort(key=lambda it: (it[1], it[2]))
                        ex_ = sorted(dom_stop.get(st2, ()), key=lambda e_: e_[1]); fr_ = []
                        if len(lst_) >= 256:
                            # A hub: the same test in numpy, the states as 64-bit words. The pure-Python scan below is
                            # quadratic in the nodes at one stop (89 s for an 844k frontier, 64k at one airport). It
                            # compares against every earlier queued node, kept or not; a dropped one was beaten by a
                            # kept one and _beats is transitive, so the answer is the same.
                            ids_ = {}
                            aid_ = lambda x_: -1 if x_ is None else ids_.setdefault(x_, len(ids_))
                            wd_ = lambda m_: [(m_ >> (64 * k_)) & M64_ for k_ in range(NW_)]
                            QW = np.array([wd_(mask_of(it[5])) for it in lst_], dtype=np.uint64)
                            QS = np.array([it[1] for it in lst_], dtype=np.float64)
                            QA = np.array([aid_(it[6]) for it in lst_], dtype=np.int64)
                            EW = np.array([wd_(e_[0]) for e_ in ex_], dtype=np.uint64).reshape(-1, NW_)
                            ES = np.array([e_[1] for e_ in ex_], dtype=np.float64)
                            EA = np.array([aid_(e_[2]) for e_ in ex_], dtype=np.int64)
                            cut_ = np.searchsorted(ES, QS, 'right')
                            for i_ in range(len(lst_)):
                                w_, s2_, a2_, k_ = QW[i_], QS[i_], QA[i_], int(cut_[i_])
                                if k_:
                                    sup_ = ((EW[:k_] & w_) == w_).all(axis=1)
                                    if a2_ != -1: sup_ &= (EA[:k_] == a2_) | (ES[:k_] + MIN_TRANSFER <= s2_)
                                    if sup_.any(): nA_ += 1; continue
                                if i_:
                                    sup_ = ((QW[:i_] & w_) == w_).all(axis=1)
                                    if a2_ != -1: sup_ &= (QA[:i_] == a2_) | (QS[:i_] + MIN_TRANSFER <= s2_)
                                    if sup_.any(): nB_ += 1; continue
                                alive.append(lst_[i_])
                            continue
                        for it in lst_:
                            mk2, sp2, ab2 = mask_of(it[5]), it[1], it[6]
                            hit_ = False
                            for m_, s_, b_ in ex_:
                                if s_ > sp2: break                     # by time: no later label can beat it
                                if (m_ & mk2) == mk2 and (b_ == ab2 or ab2 is None or s_ + MIN_TRANSFER <= sp2):
                                    hit_ = True; break
                            if hit_: nA_ += 1; continue
                            for m_, s_, b_ in fr_:
                                if (m_ & mk2) == mk2 and s_ <= sp2 and (b_ == ab2 or ab2 is None or s_ + MIN_TRANSFER <= sp2):
                                    hit_ = True; break
                            if hit_: nB_ += 1; continue
                            fr_.append((mk2, sp2, ab2)); alive.append(it)
                    front_drops[1] += nA_; front_drops[2] += nB_
                    print(f'  sweep: {nA_} beaten by an expanded node, {nB_} by a queued one '
                          f'({time.time() - t_dom:.0f} s)', flush=True)
                if layered: cur_ = q.cur; q = LQ(alive); q.cur = cur_
                else: q = alive; heapq.heapify(q)
                print(f'  [{time.time() - t_run:5.0f}s] frontier swept {before} -> {len(q)} '
                      f'(only provably dead{" or dominated" if a.front_dom == "all" else ""} nodes dropped)', flush=True)
                next_dom[0] = max(200000, 2 * len(q))
                if full_ and len(q) > a.queue:
                    print(f'  frontier is {len(q)} and all of it is still live; raise --queue rather than '
                          f'guess which to discard', flush=True)
                    break
        if pool_ is not None: pool_.terminate()
        if len(q): save_queue('stopped with nodes queued')

    sys.setrecursionlimit(20000)

    def census(q):
        """What was still in the queue when the budget ran out.

        `deepest` is printed at pop, before the death tests, so a high-water mark of 31 can be a node that
        died on the next line. Twenty minutes without a 32nd state says only that no surviving expansion
        minted one, and that is consistent with three different situations: a queue full of doomed chains
        nobody has killed yet, a live deep layer the ranking never chooses, and a shallow queue where the
        deep number was one lucky dive. The counters cannot tell them apart. A census can.
        """
        if not q: print('  queue empty at exit'); return
        hist = defaultdict(int)
        for e in q: hist[len(e[5])] += 1
        print(f'  queue at exit: {len(q)} nodes, depth ' +
              ' '.join(f'{d}:{hist[d]}' for d in sorted(hist, reverse=True)[:12]), flush=True)
        if L is None: return
        # Every bucket, not just the deepest. The first version took top = max(hist) and examined only
        # nodes at that depth, which answered "is the best number real" and not the question worth asking,
        # which is how far up the queue is alive at all. It reported the single 31-state node as dead and
        # said nothing about the sixteen at 30 or the thirteen at 29, so a queue whose entire top third was
        # doomed read the same as one with a live layer the ranking never picked.
        per = {}                    # depth -> (total, per-state live, pair live)
        live_by_d = defaultdict(list)
        for e in q:
            stop_, t_, coll_ = e[3], e[4], e[5]
            d_ = len(coll_)
            tot, ps, pr = per.get(d_, (0, 0, 0))
            if t_ > L_end[stop_]: per[d_] = (tot + 1, ps, pr); continue
            col_ = L[:, stop_]
            owed_ = [y for y in range(N_STATES) if y not in coll_]
            if any(t_ > col_[y] for y in owed_): per[d_] = (tot + 1, ps, pr); continue
            alive = PT is None or len(owed_) < 2 or not PT.dead(int(stop_), float(t_), owed_)
            if alive: live_by_d[d_].append((stop_, t_, owed_))
            per[d_] = (tot + 1, ps + 1, pr + (1 if alive else 0))
        if PT is None:
            print('  per-state live by depth ' + ' '.join(f'{d}:{per[d][1]}/{per[d][0]}'
                  for d in sorted(per, reverse=True)[:12]), flush=True)
            print('  (no pair table; the per-state number is what the push side already guarantees and is '
                  'therefore not evidence. --pairs report builds the table and prunes nothing.)', flush=True)
        else:
            print('  pair-live by depth ' + ' '.join(f'{d}:{per[d][2]}/{per[d][0]}'
                  for d in sorted(per, reverse=True)[:12]), flush=True)
            deadest = [d for d in sorted(per, reverse=True) if per[d][1] and not per[d][2]]
            wall = max(live_by_d) if live_by_d else None
            ps_top = max((d for d in per if per[d][1]), default=None)
            print(f'  deepest node the per-state test keeps: {ps_top}; deepest that survives the pair '
                  f'test: {wall if wall is not None else "none"}'
                  + (f'. The {len(deadest)} deeper buckets are bookkeeping.' if deadest else ''), flush=True)
            # Name the tightest real casualty at the deepest bucket the per-state test still believed in.
            for d_ in sorted(per, reverse=True):
                if per[d_][1] and not per[d_][2]:
                    for e in q:
                        if len(e[5]) != d_: continue
                        owed_ = [y for y in range(N_STATES) if y not in e[5]]
                        if len(owed_) < 2 or not PT.dead(int(e[3]), float(e[4]), owed_): continue
                        m_, y_, z_ = PT.worst(int(e[3]), float(e[4]), owed_)
                        print(f'    at {d_} states, e.g. {R.stop_name[e[3]][:30]:30s} {ab(y_)} & {ab(z_)} '
                              f'miss by {-m_ / 3600:.1f} h', flush=True)
                        break
                    break
        for stop_, t_, owed_ in (live_by_d[max(live_by_d)] if live_by_d else [])[:5]:
            print(f'    {R.stop_name[stop_][:30]:30s} owes {" ".join(ab(y) for y in owed_[:18])}', flush=True)

    def confirm(path_):
        """Hand the route back to the router and see if it agrees. The search must not be the only witness
        to its own result.

        Two bugs tonight produced routes that do not exist: states were credited at every stop a ride passed
        without anyone getting off or any time being charged, and a chain was accepted for collecting all 48
        while standing somewhere that was not the end. Neither could have survived this check, because the
        router evaluates the state order independently and would not have reproduced the finish. Anything the
        search believes and the router will not confirm is a bug in the search, and saying so loudly is worth
        more than the result."""
        if not path_: return None
        rides_ = [x for x in path_ if x[0] is not None]
        if not rides_: return None
        st0_ = rides_[0][1]; t0_ = rides_[0][3]
        # Flight routers (hfcyttec): the greedy order evaluator below cannot read flight trip keys and raised on
        # every result, so complete=False meant nothing (audit, Nov 7). hfcyttec/verify_flights.py replays the
        # path leg by leg under the flight rules; it is the second witness there.
        if os.environ.get('BUS48_FLIGHTS') == '1' and os.environ.get('BUS48_ROUTER'):
            try:
                import tempfile
                import verify_flights as vf_
                rec_ = route_record(path_, path_[-1][4] - path_[0][3], set(), False)
                fd_, tmp_ = tempfile.mkstemp(suffix='.pkl'); os.close(fd_)
                try:
                    pickle.dump(rec_, open(tmp_, 'wb'))
                    h_, _, errs_, RV_, got_ = vf_.verify(tmp_, os.environ['BUS48_ROUTER'])
                finally:
                    os.remove(tmp_)
                if errs_: return (f'verify_flights: {len(errs_)} rule errors, first: {errs_[0]}', h_)
                held_ = {i for i, n in enumerate(RV_.state_names) if n in set((a.have or '').split(','))}
                held_.add(int(RV_.state[st0_])) if RV_.state[st0_] >= 0 else None
                need_ = {i for i in range(len(RV_.state_names))} - held_
                miss_ = sorted(RV_.state_names[i] for i in need_ - got_)
                if miss_: return ('verify_flights: never claims ' + ' '.join(miss_), h_)
                return ('router confirms', h_)
            except Exception as e:
                return (f'could not be checked by verify_flights ({type(e).__name__}: {e})', None)
        # The order the router follows has to hold every state the chain is in, including the ones a ride only
        # passes through (Oct 20: X's West Virginia, on the Harrisburg -> Indianapolis bus). Built from boarding
        # and alighting stops alone it dropped WV, the router picked a bus that skips it, and a real route
        # (232.30 h, X itself) was reported unconfirmed. route_record already gets this right; use it.
        order_ = route_record(path_, 0.0, set(), True)['order']
        try:
            import time_search as ts_
            from time_search import Search as S_
            SS = S_(R, st0_, t0_, [], 1)
            ts_.bind(R, st0_, t0_, SS)
            f_, legs_ = SS.evaluate(order_)
            if f_ == float('inf'): return ('the router cannot follow this order at all', None)
            miss_ = [ab(x) for x in SS.missing(legs_)]
            if miss_: return ('router says it never reaches ' + ' '.join(miss_), (f_ - t0_) / 3600)
            # Finishing somewhere is not finishing at the end. The search refuses a chain that holds all 48
            # while standing somewhere other than END_ST, and this second witness was not checking the same
            # thing, so a route that collected everything and stopped in the wrong state could have been
            # reported as confirmed. Adversarial review found this; it had not bitten yet.
            if END_ST is not None:
                end_stop_ = final_stop(legs_)
                if end_stop_ is None or int(R.state[end_stop_]) != END_ST:
                    where_ = ab(int(R.state[end_stop_])) if end_stop_ is not None else '?'
                    return (f'router reaches every state but finishes in {where_}, not {ab(END_ST)}',
                            (f_ - t0_) / 3600)
            # A greedy order evaluation can collect every state and still not be this path: chasing pass-through
            # states as separate targets takes other buses (step 1, Oct 20: path 232.30 h, order 256.3 h). Say so
            # instead of confirming a different route. verify_path.py replays the path itself, leg by leg.
            mine_ = (path_[-1][4] - t0_) / 3600
            if (f_ - t0_) / 3600 > mine_ + 0.05:
                return (f'router follows the order but takes {(f_ - t0_) / 3600:.2f} h against the path, {mine_:.2f} h '
                        f'(greedy order evaluation); check the path with verify_path.py', (f_ - t0_) / 3600)
            return ('router confirms', (f_ - t0_) / 3600)
        except Exception as e:
            return (f'could not be checked ({type(e).__name__}: {e})', None)

    if back:
        if L is None:
            print('backward needs --end and --by to anchor the deadline'); return
        print(f'\nbackward from {a.end} at {datetime.fromtimestamp(D, ZoneInfo(a.tz)):%a %Y-%m-%d %H:%M}, '
              f'free start, limit {a.target} h\n', flush=True)
        backward_search()
        el2 = time.time() - t_run
        print(f'\n{seen_nodes[0]} nodes in {el2:.0f} s ({seen_nodes[0] / max(el2, 1):.0f}/s); '
              f'deepest {deepest[0]}/{NEED} states')
        if a.foot_dom: print(f'--foot-dom: {foot_drops[0]} popped nodes covered by a later copy a footpath away')
        if PT is not None:
            print(f'mirror prune at push: {pair_kills[0]} killed by a single or a pair, {triple_kills[0]} by a triple, '
                  f'{quad_kills[0]} by a quad' + ('' if NEED == N_STATES else ' (off: --states below 48)'))
        if QT is not None:
            print(f'mirror quads: {len(QT.have)} on disk, {QT.scans} scans this run (built {QT.built})', flush=True)
            QT.close()
        census(last_q[0] or [])
        if best[0] is None:
            print(f'nothing reached {NEED} states under {a.target} h in the budget')
            if a.out and deep_path[0] is not None:
                sp_, pa_, co_ = deep_path[0]
                pickle.dump(route_record(pa_, sp_, co_, False, back_=True), open(a.out, 'wb'))
                print(f'wrote {a.out}: the deepest chain, {len(co_)} states over {len(pa_)} rides, '
                      f'{sp_ / 3600:.1f} h. Not a route; the input repair_probe wants.')
        else:
            spent, path, coll_ = best[0]
            print(f'best {spent / 3600:.2f} h, starting {R.fmt_time(D - spent, path[-1][1]) if path else "?"}')
            chk = confirm(path[::-1])
            if chk: print(f'  independent check: {chk[0]}' + (f', {chk[1]:.2f} h' if chk[1] is not None else ''))
            agreed = bool(chk) and chk[0] == 'router confirms'
            if a.out:
                # Backward wrote nothing at all on success, so a route found this way was printed and lost.
                pickle.dump(route_record(path, spent, coll_, agreed, back_=True), open(a.out, 'wb'))
                print('wrote', a.out + ('' if agreed else '  (complete=False: the router did not confirm it)'))
            for trip, frm, to, bt, at, wy, _seg in path[::-1]:
                info = R.trip_info.get(trip, ('', '')) if trip else ('', 'border walk-in')
                print(f'   {R.fmt_time(bt, frm)} {R.stop_name[frm][:26]:26s} -> {R.fmt_time(at, to)} '
                      f'{R.stop_name[to][:26]:26s} {(info[1] or info[0])[:24]}'
                      + (f' + walk into {ab(wy)}' if wy is not None else ''))
        return
    if START is None: print('need --start'); return
    start_states = set()      # a walk-in at the start is a move like any other, and costs its time
    if R.state[START] >= 0: start_states.add(int(R.state[START]))
    t_first = T0
    if a.resume_at:
        t_first = datetime.fromisoformat(a.resume_at).replace(tzinfo=ZoneInfo(a.tz)).timestamp()
        for ab_ in (a.have or '').split(','):
            if ab_.strip(): start_states.add(R.state_names.index(inv[ab_.strip()]))
        print(f'  resuming at {R.stop_name[START]} {R.fmt_time(t_first, START)}, {(t_first - T0) / 3600:.1f} h in, '
              f'{len(start_states)} states held', flush=True)
    if a.mode == 'best': best_first(START, t_first, frozenset(start_states))
    else: dfs(START, T0, frozenset(start_states), None, [])
    el = time.time() - t_run
    if SPLIT is not None:
        hp = a.harvest or ((a.out or '../out/mitm') + '.harvest')
        emptied = last_q[0] is not None and len(last_q[0]) == 0
        pickle.dump({'split': SPLIT, 'T0': T0, 'start': START, 'by': a.by, 'complete': emptied,
                     'labels': harvest}, open(hp, 'wb'))
        by_n = defaultdict(int)
        for _s, _t, m_, _p in harvest: by_n[bin(m_).count('1')] += 1
        print(f'\nharvest: {len(harvest)} labels at {len(set(h[0] for h in harvest))} stops -> {hp}; queue '
              f'{"EMPTIED, the harvest is complete" if emptied else "NOT emptied, the harvest is partial"}')
        print('  labels by states held: ' + ' '.join(f'{k}:{v}' for k, v in sorted(by_n.items())))
    print(f'\n{seen_nodes[0]} nodes in {el:.0f} s ({seen_nodes[0] / max(el, 1):.0f}/s), {sum(len(v) for v in dom_stop.values())} kept '
          f'(stop, states); deepest {deepest[0]}/{NEED} states')
    if a.front_dom != 'off':
        print(f'--front-dom {a.front_dom}: not queued {front_drops[0]} (an expanded twin got there first) + '
              f'{front_drops[3]} (a queued twin did); swept {front_drops[1]} beaten by an expanded node and '
              f'{front_drops[2]} by a queued one')
    if a.goal:
        print(f'goal scans: {goal_scans[0]}, one forward scan per node expanded; distinct (stop, t) {len(goal_keys[0])}, '
              f'(stop, t, t_end) {len(goal_keys[1])}; cache hits {goal_hits[0]}')
    if a.xprobe and pri_fn[0] is not None and last_q[0] is not None:
        import pickle as _pk2
        import time_search as ts2
        from time_search import Search as _S2
        dx = _pk2.load(open(a.xprobe, 'rb'))
        stx = R.stop_name.index(dx['start'])
        Sx = _S2(R, stx, dx['t0'], [], 1)
        ts2.bind(R, stx, dx["t0"], Sx)
        _, legsx = Sx.evaluate(dx['order'])
        qp = sorted(it[0] for it in last_q[0])
        colx = set(); 
        if R.state[stx] >= 0: colx.add(int(R.state[stx]))
        print(f'xprobe: {dx["start"][:30]} order, ranked against the final frontier of {len(qp)} nodes ({a.frontier})')
        # The same frontier re-ranked under other slack weights, so one run answers what --slack-weight would have
        # done to the reference's place in each layer. Approximate in one direction only: the frontier itself was
        # shaped by this run's weight. Slack is recomputed from each node's stop, clock and states, nothing stored.
        XW = (0, 1, 3, 10, 30, None)                     # None: slack alone, spent ignored
        qlay = defaultdict(list)                         # layer -> [(spent, slack)]
        if L is not None:
            for it in last_q[0]: qlay[len(it[5])].append((it[1], node_slack(it[3], it[4], it[5])))
        qarr = {k: (np.array([s for s, _ in v]), np.array([x for _, x in v])) for k, v in qlay.items()}
        xdump = []
        nleg = 0
        for l in legsx:
            if l[0] == 'ride':
                _, trip, bs, bt, al, at = l
                for kk in trip_conns.get(trip, ()):
                    if R.dep[kk] >= bt - 1 and R.arr[kk] <= at + 1 and R.state[R.cto[kk]] >= 0: colx.add(int(R.state[R.cto[kk]]))
                stop_, t_ = al, at
            else:
                if R.walk_collects(l[2]): colx.add(int(R.state[l[2]]))
                stop_, t_ = l[2], l[4]
            nleg += 1
            if T0 <= t_ and (nleg % 4 == 0):
                px = pri_fn[0](t_ - T0, len(colx), stop_, t_, frozenset(colx))
                if a.frontier == 'depth':
                    # Ranked inside its own layer, which is the only competition it has under round-robin.
                    qp = sorted(it[0] for it in last_q[0] if len(it[5]) == len(colx))
                rk = bisect.bisect_left(qp, px)
                print(f'    leg {nleg:2d} {R.stop_name[stop_][:26]:26s} {len(colx):2d} states, {(t_ - T0) / 3600:6.1f} h: '
                      f'would pop after {rk} of {len(qp)}' + ('' if node_slack(stop_, t_, frozenset(colx)) >= 0 else '  (past the deadline tables)'))
                if len(colx) in qarr:
                    sp_q, sl_q = qarr[len(colx)]; sx = node_slack(stop_, t_, frozenset(colx)); spx = t_ - T0
                    xdump.append((nleg, len(colx), spx, sx, R.stop_name[stop_], tuple(sorted(ab(y) for y in colx)), px,
                                  PT.worst(int(stop_), float(t_), [y for y in range(N_STATES) if y not in colx])[0] if PT is not None else None))
                    rr = [int(((sp_q - w * sl_q) < (spx - w * sx)).sum()) if w is not None else int((sl_q > sx).sum())
                          for w in XW]
                    owx = [y for y in range(N_STATES) if y not in colx]
                    pm = (f'   pair margin {PT.worst(int(stop_), float(t_), owx)[0] / 3600:+.2f} h'
                          if PT is not None and len(owx) >= 2 else '')
                    print('        ahead of it at slack weight ' +
                          '  '.join(f'{"slack" if w is None else w}:{r}' for w, r in zip(XW, rr)) + pm)
        if qarr:
            # Every queued node in the layers the reference passes through, with the stops its path visited, so the
            # competitors ahead of the reference can be read rather than only counted.
            def _ends(path_):
                return tuple(R.stop_name[l[4] if l[0] == 'ride' else l[2]] for l in path_
                             if isinstance(l, tuple) and l and l[0] in ('ride', 'walk'))
            xl = {d[1] for d in xdump}
            def _pm(it):                         # pair margin: the tightest pair of owed states, exact from PT
                ow_ = [y for y in range(N_STATES) if y not in it[5]]
                return PT.worst(int(it[3]), float(it[4]), ow_)[0] if PT is not None and len(ow_) >= 2 else None
            items = {k: [(it[0], it[1], R.stop_name[it[3]], it[4], tuple(sorted(ab(y) for y in it[5])),
                          node_slack(it[3], it[4], it[5]), _ends(it[7]), _pm(it)) for it in last_q[0] if len(it[5]) == k]
                     for k in xl}
            _pk2.dump({'layers': qarr, 'x': xdump, 'items': items}, open('../out/xprobe_last.pkl', 'wb'))
            print('    frontier (spent, slack) per layer and the reference nodes -> ../out/xprobe_last.pkl')
    if dead_end:
        tot = sum(v[0] for v in dead_end.values())
        print(f'kill spots: {tot} expanded nodes had no surviving ride; top stops (dead ends, at 25+ states, deepest):')
        for st_, v in sorted(dead_end.items(), key=lambda kv: -kv[1][0])[:15]:
            print(f'    {R.stop_name[st_][:40]:40s} {v[0]:7d} {v[1]:7d}  {v[2]:2d}/48')
        deep_ = sorted(((v[1], st_) for st_, v in dead_end.items() if v[1]), reverse=True)[:8]
        if deep_:
            print('  where chains at 25+ states died: ' + ', '.join(f'{R.stop_name[st_][:24]} {n_}' for n_, st_ in deep_))
    if CM is not None:
        print(f'menu: {"C" if a.menu != "py" else "py"}, {CM["total"][0]} candidates scored'
              + (f', {menu_checked[0]} nodes checked against the Python menu, all identical' if a.menu == 'check' else '')
              + (f'; city_scan C = Python on {cs_checked[0]} scans' if a.menu == 'check' and a.city_hop else ''))
    if PT is not None:
        print('pair table built, prune switched off (--pairs report); the census below is the measurement'
              if a.pairs == 'report' else
              f'pair prune at {a.pairs}: {pair_kills[0]} nodes killed for owing an uncollectable pair')
        # Stuck report (Nick, Nov 18 2026): where the search gives up, not what the winner does. Counting only.
        if pair_by:
            print('  stuck: pairs that killed the most chains: ' + ', '.join(
                f'{ab(y_)}+{ab(z_)} {n_}' for (y_, z_), n_ in sorted(pair_by.items(), key=lambda kv: -kv[1])[:10]))
        if pair_at:
            print('  stuck: stops where chains were killed for a pair: ' + ', '.join(
                f'{R.stop_name[st_][:22]} {n_}' for st_, n_ in sorted(pair_at.items(), key=lambda kv: -kv[1])[:10]))
    if last_q[0]:
        near = [e for e in last_q[0] if len(e[5]) >= NEED - 3]
        if near:
            ow_, at_ = defaultdict(int), defaultdict(int)
            for e in near:
                at_[int(e[3])] += 1
                for y_ in range(N_STATES):
                    if y_ not in e[5]: ow_[y_] += 1
            print(f'  stuck: {len(near)} queued chains 1-3 countries short; they owe ' + ', '.join(
                f'{ab(y_)} {n_}' for y_, n_ in sorted(ow_.items(), key=lambda kv: -kv[1])[:10]))
            print('  stuck: and are standing at ' + ', '.join(
                f'{R.stop_name[st_][:22]} {n_}' for st_, n_ in sorted(at_.items(), key=lambda kv: -kv[1])[:10]))
    if TE is not None:
        print(f'tour shortfall: {len(tour_scored)} nodes scored at pop, {tour_moved[0]} moved back; '
              f'{TE.calls} tour estimates, {TE.tree_builds} shortest-path trees', flush=True)
    if TT is not None:
        print(f'triple prune at push: {triple_kills[0]} nodes killed for owing an uncollectable triple; '
              f'{len(TT.T)} triples, {TT.scans} scans this run ({TT.scan_s:.0f} s)', flush=True)
        TT.save()
    if QT is not None:
        print(f'quad prune at push: {quad_kills[0]} nodes killed for owing an uncollectable quad; '
              f'{len(QT.Q)} quads, {QT.scans} scans this run (built {QT.built})', flush=True)
        QT.close()
    census(last_q[0] or [])
    if best[0] is None:
        print(f'nothing reached {NEED} states under {a.target} h in the budget')
        if a.out and deep_path[0] is not None:
            sp_, pa_, co_ = deep_path[0]
            pickle.dump(route_record(pa_, sp_, co_, False), open(a.out, 'wb'))
            print(f'wrote {a.out}: the deepest chain, {len(co_)} states over {len(pa_)} rides, '
                  f'{sp_ / 3600:.1f} h. Not a route; the input repair_probe wants.')
    else:
        spent, path, best_states = best[0]
        print(f'best {spent / 3600:.2f} h over {len(path)} rides')
        chk = confirm(path)
        if chk: print(f'  independent check: {chk[0]}' + (f', {chk[1]:.2f} h' if chk[1] is not None else ''))
        agreed = bool(chk) and chk[0] == 'router confirms'
        for trip, s, to, t, at, wy, _seg in path[:60]:
            info = R.trip_info.get(trip, ('', ''))
            print(f'   {R.fmt_time(t, s)} {R.stop_name[s][:26]:26s} -> {R.fmt_time(at, to)} {R.stop_name[to][:26]:26s} '
                  f'{(info[1] or info[0])[:24]}' + (f' + walk into {ab(wy)}' if wy is not None else ''))
        if a.out:
            # complete=True means the router agreed, not merely that the search stopped looking. A route it
            # refused is still worth writing, because the disagreement is the interesting artifact, but
            # labelling it complete would hand a reader a route the second witness rejected.
            pickle.dump(route_record(path, spent, best_states, agreed), open(a.out, 'wb'))
            print('wrote', a.out + ('' if agreed else '  (complete=False: the router did not confirm it)'))
            if alts:
                pickle.dump([route_record(p_, sp_, co_, False) for sp_, p_, co_ in alts], open(a.out + '.alts', 'wb'))
                print(f'wrote {a.out}.alts: {len(alts)} routes under the {FLOOR / 3600:.2f} h floor (not router-checked)')


if __name__ == '__main__':
    main()
