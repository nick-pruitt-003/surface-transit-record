"""flight_menu.c against the flight connection rules, with no router.

A hub, two flights and one drive chain. The ceiling is open, so every survivor is there because of a rule:
which drive departure is offered, when a new country is claimed twice, and the states-order rank.
"""
import os, sys
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ride_search import load_flight_menu, unpack_states

LIB = load_flight_menu()
assert LIB is not None, 'flight_menu.c did not compile'
CT = LIB._ct

# departures at stop 0, by time: drive 50, drive 70, flight 100, flight 130, drive 200
BCONN = np.array([2, 3, 0, 1, 4], np.int32)
BDEP = np.array([50, 70, 100, 130, 200], np.float64)
BPTR = np.array([0, 5, 5, 5], np.int32)
TCONN = np.arange(5, dtype=np.int32)
TPTR = np.arange(6, dtype=np.int32)
CONN_POS = np.zeros(5, np.int32)
CTRIP = np.arange(5, dtype=np.int32)
CTO = np.array([1, 1, 2, 2, 2], np.int32)
DEP = np.array([100, 130, 50, 70, 200], np.float64)
ARR = np.array([200, 190, 80, 100, 230], np.float64)
STATE = np.array([-1, 0, 1], np.int32)
IS_DRIVE = np.array([0, 0, 1, 1, 1], np.uint8)
CHAIN = np.array([-1, -1, 0, 0, 0], np.int32)
FPTR = np.zeros(4, np.int32)
FTO = np.zeros(1, np.int32)
FW = np.zeros(1, np.float64)
WPTR = np.zeros(4, np.int32)
WY = np.zeros(1, np.int32)
WW = np.zeros(1, np.float64)
INF = np.full(3, 1e18)
L = np.full((2, 3), 1e18)
SEEN = np.zeros(5, np.int32)
CHAIN_SEEN = np.zeros(1, np.int32)
WIDTH = 10
OUT = dict(to=np.zeros(WIDTH, np.int32), at=np.zeros(WIDTH), trip=np.zeros(WIDTH, np.int32),
           got=np.zeros(WIDTH * 4, np.uint64), walk=np.full(WIDTH, -1, np.int32),
           k=np.zeros(WIDTH, np.int32), kk=np.zeros(WIDTH, np.int32), total=np.zeros(1, np.int64))


def p(a, kind):
    return np.ascontiguousarray(a).ctypes.data_as(CT[kind])


def run(t, ground, sp_ok, aboard=-2, goal=(), collected=(), width=WIDTH, n_states=2, wptr=None, wy=None, ww=None):
    SEEN[:] = 0
    CHAIN_SEEN[:] = 0
    col = np.zeros(4, np.uint64)
    for y in collected:
        col[y >> 6] |= np.uint64(1) << np.uint64(y & 63)
    gt = np.array([g[0] for g in goal], np.int32) if goal else np.zeros(1, np.int32)
    gs = np.array([g[1] for g in goal], np.int32) if goal else np.zeros(1, np.int32)
    cap = np.full(3, 1e18)
    n = LIB.flight_menu_top(
        0, float(t), int(aboard), -1, int(ground), int(sp_ok), p(col, 'U64p'),
        3, n_states, 5,
        p(BPTR, 'Ip'), p(BCONN, 'Ip'), p(BDEP, 'Dp'), p(TPTR, 'Ip'), p(TCONN, 'Ip'), p(CONN_POS, 'Ip'),
        p(CTRIP, 'Ip'), p(CTO, 'Ip'), p(ARR, 'Dp'), p(DEP, 'Dp'), p(STATE, 'Ip'),
        p(IS_DRIVE, 'Bp'), p(CHAIN, 'Ip'), p(FPTR, 'Ip'), p(FTO, 'Ip'), p(FW, 'Dp'),
        p(wptr if wptr is not None else WPTR, 'Ip'), p(wy if wy is not None else WY, 'Ip'),
        p(ww if ww is not None else WW, 'Dp'),
        p(L, 'Dp'), p(INF, 'Dp'), p(cap, 'Dp'),
        1000.0, 40.0, 60.0, 1, len(goal), p(gt, 'Ip'), p(gs, 'Ip'), width,
        p(SEEN, 'Ip'), p(CHAIN_SEEN, 'Ip'), 0,
        p(OUT['to'], 'Ip'), p(OUT['at'], 'Dp'), p(OUT['trip'], 'Ip'), p(OUT['got'], 'U64p'),
        p(OUT['walk'], 'Ip'), p(OUT['k'], 'Ip'), p(OUT['kk'], 'Ip'), p(OUT['total'], 'LLp'))
    assert n >= 0, n
    return [(int(OUT['trip'][i]), float(OUT['at'][i]), unpack_states(OUT['got'][i * 4:(i + 1) * 4], n_states),
             int(OUT['walk'][i])) for i in range(n)]


def check(name, got, want):
    assert got == want, f'{name}\n got  {got}\n want {want}'
    print(f'ok  {name}')


# On the ground at t=40 the 50 departure is boardable, so the later ones of that chain are not.
check('first drive, then claims before airside',
      run(40, ground=1, sp_ok=1),
      [(2, 80.0, frozenset({1}), -1),
       (1, 250.0, frozenset({0}), -1), (0, 260.0, frozenset({0}), -1),
       (1, 190.0, frozenset(), -1), (0, 200.0, frozenset(), -1)])

# Airside, the 50 and 70 departures miss the 40 min connection and must not hide the 200 one.
check('later drive survives an early miss',
      run(40, ground=0, sp_ok=0),
      [(4, 230.0, frozenset({1}), -1),
       (1, 250.0, frozenset({0}), -1), (0, 260.0, frozenset({0}), -1),
       (1, 190.0, frozenset(), -1), (0, 200.0, frozenset(), -1)])

# Aboard trip 0, same-plane: its 100 departure needs no further gap. Trip 1 at 130 still does, and misses it.
check('same-plane reboard skips the connection minimum',
      run(100, ground=0, sp_ok=1, aboard=0),
      [(4, 230.0, frozenset({1}), -1), (0, 260.0, frozenset({0}), -1), (0, 200.0, frozenset(), -1)])

# The goal ride outranks an earlier collecting drive, and its airside option outranks that drive too.
check('goal ride first',
      run(40, ground=1, sp_ok=1, goal=((1, 1),)),
      [(1, 250.0, frozenset({0}), -1), (1, 190.0, frozenset(), -1),
       (2, 80.0, frozenset({1}), -1), (0, 260.0, frozenset({0}), -1), (0, 200.0, frozenset(), -1)])

check('width keeps the two best',
      run(40, ground=1, sp_ok=1, width=2),
      [(2, 80.0, frozenset({1}), -1), (1, 250.0, frozenset({0}), -1)])

# Country 0 already held: one option at landing, not a claim, and the drive is the only collector.
check('already held: no claim option',
      run(40, ground=1, sp_ok=1, collected={0}),
      [(2, 80.0, frozenset({1}), -1), (1, 190.0, frozenset({0}), -1), (0, 200.0, frozenset({0}), -1)])

wptr = np.array([0, 0, 0, 1], np.int32)
check('walk-in collects a second country and ranks first',
      run(40, ground=1, sp_ok=1, wptr=wptr, wy=np.array([0], np.int32), ww=np.array([10.0])),
      [(2, 100.0, frozenset({0, 1}), 0), (2, 80.0, frozenset({1}), -1),
       (1, 250.0, frozenset({0}), -1), (0, 260.0, frozenset({0}), -1),
       (1, 190.0, frozenset(), -1), (0, 200.0, frozenset(), -1)])

# Bit 196 sits in word 3. One flight, one stop.
hi_state = np.array([-1, 196], np.int32)
hi_bptr = np.array([0, 1, 1], np.int32)
hi_l = np.full((197, 2), 1e18)
hi_inf = np.full(2, 1e18)
hi_seen = np.zeros(1, np.int32)
hi_chain = np.zeros(1, np.int32)
col = np.zeros(4, np.uint64)
n = LIB.flight_menu_top(
    0, 0.0, -2, -1, 1, 1, p(col, 'U64p'), 2, 197, 1,
    p(hi_bptr, 'Ip'), p(np.array([0], np.int32), 'Ip'), p(np.array([0.0]), 'Dp'),
    p(np.array([0, 1], np.int32), 'Ip'), p(np.array([0], np.int32), 'Ip'), p(np.zeros(1, np.int32), 'Ip'),
    p(np.zeros(1, np.int32), 'Ip'), p(np.array([1], np.int32), 'Ip'), p(np.array([50.0]), 'Dp'),
    p(np.array([0.0]), 'Dp'), p(hi_state, 'Ip'), p(np.zeros(1, np.uint8), 'Bp'), p(np.array([-1], np.int32), 'Ip'),
    p(np.zeros(3, np.int32), 'Ip'), p(FTO, 'Ip'), p(FW, 'Dp'), p(np.zeros(3, np.int32), 'Ip'), p(WY, 'Ip'), p(WW, 'Dp'),
    p(hi_l, 'Dp'), p(hi_inf, 'Dp'), p(hi_inf, 'Dp'),
    1000.0, 0.0, 60.0, 1, 0, p(np.zeros(1, np.int32), 'Ip'), p(np.zeros(1, np.int32), 'Ip'), 4,
    p(hi_seen, 'Ip'), p(hi_chain, 'Ip'), 0,
    p(OUT['to'], 'Ip'), p(OUT['at'], 'Dp'), p(OUT['trip'], 'Ip'), p(OUT['got'], 'U64p'),
    p(OUT['walk'], 'Ip'), p(OUT['k'], 'Ip'), p(OUT['kk'], 'Ip'), p(OUT['total'], 'LLp'))
assert n == 2, n
check('state 196 is a bit in word 3',
      [unpack_states(OUT['got'][i * 4:(i + 1) * 4], 197) for i in range(n)],
      [frozenset({196}), frozenset()])
