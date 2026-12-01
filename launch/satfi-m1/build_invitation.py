#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""`frost-signer configure build` plus `--zk-relay`: the invitation adopts the ZK state contract that
is already deployed and kept current by the worker, instead of planning a fresh deployment from the
checkpoint. The launch configurator has no zk_relay field yet; this calls the same configurator build
and adds exactly one argument to its inner `setup invite` call. Nothing else changes.

Usage (SDK venv python, from the SDK root):
  build_invitation.py --config launch.json --zk-relay zk-relay.json --output launch-v1
"""
import argparse
import json
import sys
from pathlib import Path

import signer_agent.onboarding as onboarding
from signer_agent.launch_configurator import build
from signer_agent.onboarding import read_public
from signer_agent.zk_relay_deploy import validate_adoption


def build_with_adoption(config, zk_relay, output):
    adoption_path = str(Path(zk_relay).resolve())
    validate_adoption(read_public(adoption_path), read_public(config["bitcoin_policy_file"]))
    original = onboarding.main
    calls = []

    def invite_with_adoption(args):
        if args and args[0] == "invite":
            calls.append(1)
            args = list(args) + ["--zk-relay", adoption_path]
        return original(args)

    onboarding.main = invite_with_adoption
    try:
        result = build(config, output)
    finally:
        onboarding.main = original
    if calls != [1]:
        raise ValueError("ZK_RELAY_NOT_APPLIED")
    invite = json.loads((Path(output) / "invitation.json").read_text(encoding="utf-8"))
    if invite.get("zk_relay") != read_public(adoption_path):
        raise ValueError("ZK_RELAY_NOT_IN_INVITATION")
    return dict(result, zk_relay=invite["zk_relay"])


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--config", required=True)
    a.add_argument("--zk-relay", required=True, help="JSON {address, tx_hash} of the deployed ZK state contract")
    a.add_argument("--output", required=True)
    args = a.parse_args(argv)
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    print(json.dumps(build_with_adoption(config, args.zk_relay, args.output), indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, FileExistsError, OSError) as error:
        print(json.dumps(dict(status="ERROR", code=type(error).__name__, detail=str(error))))
        sys.exit(2)
