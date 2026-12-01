#!/usr/bin/env python3
"""PHYLAX Snap - wipe a key block from the PC (PhylaxWipeKeyBlock).

The PC asks the main block to wipe the key block it picked (bus address and
unique id, from PhylaxBlocks). The main block passes Trezor's WipeDevice to
it; the user confirms or cancels on the key block's own buttons. Nothing is
wiped without a press on the key block.

  1. Main block + key block: the 2-of-2 is saved.
  2. Refused: a wrong unique id (another block in its place), the main
     block's own address, an address with no block.
  3. Wipe asked, "Cancel" on the key block: nothing wiped (same unique id
     and fingerprint), and the main block takes the next request.
  4. Wipe asked, then the key block pulled out: the main block stops the
     wipe; put back, the block still has its seed and can be asked again.
  5. Wipe asked, "Confirm" on the key block: the key block has no seed and a
     new unique id (on the emulator: see step 5); the main block offers to
     set it up as a new block.

The emulated key block does not confirm by itself here: its buttons are
pressed through its debug link.

    cd ~/phylax-firmware/legacy
    uv run --with embit python ../phylax/tests/test_wipe_key.py --headless
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phylax_msgs as pm  # noqa: E402
import spike2b as s  # noqa: E402
from test_wallets import check, wait_wallets  # noqa: E402
from trezorlib import messages  # noqa: E402

KEY_FP = 0x73C5DA0A  # "abandon ... about"
# The key block shows its wipe question within this (bus round trip); the
# debug link's press is only taken while the question is on screen.
QUESTION_DELAY_S = 2.0


def key_entry(main_session):
    keys = [b for b in s.get_blocks(main_session) if int(b.kind) == 1]
    return keys[0] if keys else None


def wait_key(main_session, cond, what, timeout=30.0):
    deadline = time.time() + timeout
    k = None
    while time.time() < deadline:
        k = key_entry(main_session)
        if k is not None and cond(k):
            return k
        time.sleep(0.3)
    raise TimeoutError(f"waited {timeout:.0f} s for {what}; key block: {k}")


def ask_wipe(main_session, address, unique_id):
    return main_session.call_raw(pm.PhylaxWipeKeyBlock(address=address, unique_id=unique_id))


def ask_wipe_when_free(main_session, address, unique_id, timeout=20.0):
    """The main block shows its last result for a few seconds; a request in
    that time is taken, one while a wipe still runs is refused as busy."""
    deadline = time.time() + timeout
    while True:
        ret = ask_wipe(main_session, address, unique_id)
        if isinstance(ret, messages.Success) or time.time() > deadline:
            return ret
        if "busy" not in (ret.message or ""):
            return ret
        time.sleep(0.5)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--elf", default="firmware/trezor.elf")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()
    elf = Path(args.elf).resolve()
    if not elf.exists():
        sys.exit(f"Emulator not found: {elf}")
    for p in (s.MAIN_PORT, s.KEY_PORT):
        if s.port_answers(p):
            sys.exit(f"Something already answers on port {p}. Close running emulators first.")

    workdir = Path(tempfile.mkdtemp(prefix="phylax-wipe-key-"))
    main_blk = s.Block("Main block", s.MAIN_SEED, s.MAIN_PORT, "main", elf, workdir,
                       args.headless, autoconfirm=True, node=0)
    key = s.Block("Key block", s.KEY_SEED, s.KEY_PORT, "key", elf, workdir,
                  args.headless, autoconfirm=False, node=1)
    ok = False
    try:
        print("1. Main block + key block: the 2-of-2 is saved")
        key.start()
        main_blk.start()
        wait_wallets(main_blk.session, lambda w: len(w.wallets) == 1, "the 2-of-2")
        k = wait_key(main_blk.session, lambda k: k.fingerprint == KEY_FP and k.initialized,
                     "the key block")
        addr, uid = k.address, bytes(k.unique_id)
        check(True, f"key block {k.fingerprint:08x} at 0x{addr:02x}", "")

        print("2. Refused requests")
        ret = ask_wipe(main_blk.session, addr, bytes(12))
        check(isinstance(ret, messages.Failure) and "replaced" in (ret.message or ""),
              "a wrong unique id is refused", f"wrong unique id: {ret}")
        ret = ask_wipe(main_blk.session, 1, uid)
        check(isinstance(ret, messages.Failure), "the main block's own address is refused",
              f"main block's address: {ret}")
        ret = ask_wipe(main_blk.session, 0x7E, uid)
        check(isinstance(ret, messages.Failure), "an address with no block is refused",
              f"empty address: {ret}")
        k = key_entry(main_blk.session)
        check(k.initialized and bytes(k.unique_id) == uid, "the key block is untouched",
              f"key block changed: {k}")

        print("3. Wipe asked, Cancel on the key block: nothing wiped")
        ret = ask_wipe(main_blk.session, addr, uid)
        check(isinstance(ret, messages.Success), f"main block: {ret.message}",
              f"wipe request refused: {ret}")
        time.sleep(QUESTION_DELAY_S)
        key.ctx.debug.press_no()
        time.sleep(QUESTION_DELAY_S)
        k = key_entry(main_blk.session)
        check(k.initialized and k.fingerprint == KEY_FP and bytes(k.unique_id) == uid,
              "cancelled: same seed, same unique id", f"key block changed: {k}")

        print("4. Wipe asked, then the key block pulled out: the wipe stops")
        ret = ask_wipe_when_free(main_blk.session, addr, uid)
        check(isinstance(ret, messages.Success),
              "the main block takes a new request after the cancel",
              f"second wipe request refused: {ret}")
        time.sleep(QUESTION_DELAY_S)
        key.stop()
        deadline = time.time() + 30
        while key_entry(main_blk.session) is not None and time.time() < deadline:
            time.sleep(0.3)
        check(key_entry(main_blk.session) is None, "the main block sees it gone",
              "the key block is still listed")
        key.start()
        k = wait_key(main_blk.session, lambda k: k.initialized, "the key block, back")
        check(k.fingerprint == KEY_FP and bytes(k.unique_id) == uid,
              "put back: same seed, same unique id", f"key block changed: {k}")
        addr = k.address

        print("5. Wipe asked, Confirm on the key block: wiped")
        ret = ask_wipe_when_free(main_blk.session, addr, uid)
        check(isinstance(ret, messages.Success),
              "the main block takes a new request after the stopped wipe",
              f"wipe request refused: {ret}")
        time.sleep(QUESTION_DELAY_S)
        key.ctx.debug.press_yes()
        k = wait_key(main_blk.session, lambda k: not k.initialized, "the key block, wiped")
        # A wipe draws a new unique id from the RNG. The emulator's RNG starts
        # over at each start, and the key block was restarted in step 4: its
        # new id is the one it drew first, so it can equal the old one here.
        check(not k.initialized, "wiped: no seed", f"not wiped: {k}")
        check(k.fingerprint in (None, 0), "it reports no fingerprint",
              f"wiped block reports {k.fingerprint}")
        w = wait_wallets(main_blk.session, lambda w: len(w.wallets) == 1, "the saved wallet")
        check(not w.wallets[0].complete, "the 2-of-2 is still saved, now incomplete",
              "the wallet changed")

        print("\nWIPE KEY BLOCK TEST PASSED")
        ok = True
    finally:
        for blk in (main_blk, key):
            blk.stop()
        if ok:
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            print(f"Emulator logs kept in {workdir}")


if __name__ == "__main__":
    main()
