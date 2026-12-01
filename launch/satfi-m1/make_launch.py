#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build the operator's launch.json for `frost-signer configure build` from the single sources:
invite-params.env (economics, fees, tokens), token-metadata.json, bitcoin-policy.json and the
accepted bindings returned by `satoshifi_api.py op-bindings` (custodian WORK addresses) with labels
from the allowlist file the operator uploaded with `op-allowlist` (bindings carry no label).

participants = [operator, custodian work addresses in --order]; EVM federation threshold = all
participants; custodian (confederation + Bitcoin) threshold = max(2, ceil(0.7 c)); min_custodians =
custodian threshold. Writes nothing on any error; never overwrites --output.

Usage (run with the SDK venv python, from the SDK root):
  make_launch.py --params DIR/invite-params.env --bindings bindings.json --allowlist allowlist.json --operator 0x.. \
      --order Vladimir "Custodian 2" --evm-from-block N --btc-watch-height N \
      --deadline-days 5 --output launch.json
"""
import argparse
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

from eth_utils import is_checksum_address

from signer_agent.launch_configurator import defaults, validate


def read_env(path):
    values = {}
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip() or key.strip() in values:
            raise ValueError("PARAMS_LINE_%d" % number)
        values[key.strip()] = value.strip()
    return values


def checksum(value, name):
    if not isinstance(value, str) or not is_checksum_address(value):
        raise ValueError("ADDRESS_NOT_CHECKSUMMED:" + name)
    return value


def custodian_threshold(count):
    return max(2, (7 * count + 9) // 10)


def labels_by_personal(allowlist):
    if not isinstance(allowlist, list) or not allowlist:
        raise ValueError("ALLOWLIST_FILE")
    labels = {}
    for entry in allowlist:
        personal = checksum(entry.get("personal_address") if isinstance(entry, dict) else None, "allowlist")
        label = entry.get("label")
        if not isinstance(label, str) or not label or personal in labels or label in labels.values():
            raise ValueError("ALLOWLIST_FILE")
        labels[personal] = label
    return labels


def work_addresses(bindings, labels, order):
    if bindings.get("status") != "OK" or not isinstance(bindings.get("bindings"), list):
        raise ValueError("BINDINGS_RESPONSE")
    accepted = {}
    for row in bindings["bindings"]:
        if row.get("allowlisted") is not True:
            continue
        personal = checksum(row.get("personal_address"), "personal")
        if personal not in labels:
            raise ValueError("BINDING_NOT_IN_ALLOWLIST_FILE:%s" % personal)
        label = labels[personal]
        if label in accepted:
            raise ValueError("BINDINGS_DUPLICATE_LABEL:%s" % label)
        accepted[label] = checksum(row.get("work_address"), "work:%s" % label)
    missing = [label for label in order if label not in accepted]
    extra = sorted(set(accepted) - set(order))
    if missing or extra:
        raise ValueError("BINDINGS_ROSTER_MISMATCH:missing=%s,extra=%s" % (missing, extra))
    return [accepted[label] for label in order]


def build_config(params, base, bindings, labels, operator, order, evm_from_block, btc_watch_height, deadline_days, now):
    p = params
    operator = checksum(operator, "operator")
    if len(order) < 2 or len(set(order)) != len(order):
        raise ValueError("ORDER_NEEDS_TWO_DISTINCT_LABELS")
    custodians = work_addresses(bindings, labels, order)
    participants = [operator] + custodians
    if len({a.lower() for a in participants}) != len(participants):
        raise ValueError("PARTICIPANTS_NOT_UNIQUE")
    if not 1 <= int(deadline_days) <= 30:
        raise ValueError("DEADLINE_DAYS_RANGE")
    decimals = int(p["REWARD_TOKEN_DECIMALS"])
    funding = Decimal(int(p["CONVERTER_FUNDING"])) / (Decimal(10) ** decimals)
    c = defaults()
    economics = c["economics"]
    economics["candidate_threshold"] = p["ULR_CANDIDATE_THRESHOLD"]
    ct = custodian_threshold(len(custodians))
    c.update(
        ethereum_network="mainnet", bitcoin_network="mainnet", bitcoin_backend="zk-state-v2",
        rpc_profile="manual", income_model=p["INCOME_MODEL"], default_miner_fee_sats=p["DEFAULT_MINER_FEE_SATS"],
        deployment_mode="create", deployment_id=p["DEPLOYMENT_ID"],
        bitcoin_confirmations=p["BITCOIN_CONFIRMATIONS"], evm_confirmations="12",
        evm_discovery_from_block=str(int(evm_from_block)), bitcoin_watch_start_height=str(int(btc_watch_height)),
        token_metadata=json.loads((base / Path(p["TOKEN_METADATA"]).name).read_text(encoding="utf-8")),
        economics=economics, wrap_fee_bps=p["WRAP_FEE_BPS"], unwrap_fee_bps=p["UNWRAP_FEE_BPS"],
        participants=participants, threshold=str(len(participants)),
        custody_threshold=str(ct), min_custodians=str(ct),
        treasury=checksum(p["TREASURY"], "TREASURY"),
        token_recipient=checksum(p["DAO_TOKEN_RECIPIENT"], "DAO_TOKEN_RECIPIENT"),
        reward_token=dict(address=checksum(p["REWARD_TOKEN"], "REWARD_TOKEN"),
                          runtime_hash=p["REWARD_TOKEN_CODE_HASH"], decimals=p["REWARD_TOKEN_DECIMALS"]),
        bitcoin_policy_file=str((base / Path(p["BITCOIN_POLICY"]).name).resolve()),
        approval_deadline=str(int(now) + int(deadline_days) * 86400),
        converter_numerator=p["CONVERTER_NUMERATOR"], converter_denominator=p["CONVERTER_DENOMINATOR"],
        converter_funding_usd=format(funding.normalize(), "f"),
        deployment_fee=dict(amount=p["DEPLOYMENT_FEE_AMOUNT"],
                            treasury=checksum(p["DEPLOYMENT_FEE_TREASURY"], "DEPLOYMENT_FEE_TREASURY")),
    )
    return validate(c, complete=True)


def main(argv=None):
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--params", required=True)
    a.add_argument("--bindings", required=True)
    a.add_argument("--allowlist", required=True, help="the allowlist JSON uploaded with op-allowlist (labels)")
    a.add_argument("--operator", required=True)
    a.add_argument("--order", nargs="+", required=True, help="custodian labels from the allowlist, in roster order")
    a.add_argument("--evm-from-block", type=int, required=True)
    a.add_argument("--btc-watch-height", type=int, required=True)
    a.add_argument("--deadline-days", type=int, required=True)
    a.add_argument("--output", required=True)
    args = a.parse_args(argv)
    output = Path(args.output)
    if output.exists():
        raise FileExistsError(output)
    params_path = Path(args.params)
    config = build_config(read_env(params_path), params_path.parent, json.loads(Path(args.bindings).read_text()),
                          labels_by_personal(json.loads(Path(args.allowlist).read_text())), args.operator, args.order, args.evm_from_block, args.btc_watch_height,
                          args.deadline_days, time.time())
    temp = output.with_name(output.name + ".tmp")
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, output)
    print(json.dumps(dict(status="LAUNCH_JSON_WRITTEN", output=str(output), participants=config["participants"],
                          threshold=config["threshold"], custody_threshold=config["custody_threshold"],
                          min_custodians=config["min_custodians"], approval_deadline=config["approval_deadline"])))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, FileExistsError, OSError) as error:
        print(json.dumps(dict(status="ERROR", code=type(error).__name__, detail=str(error))))
        sys.exit(2)
