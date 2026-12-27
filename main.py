"""Offline make.fun entrypoint."""

import argparse
import json
import os
from pathlib import Path
import re
import tempfile


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_receipt(path):
    with path.open("rb") as source:
        data = source.read(16385)
    if len(data) > 16384:
        raise ValueError("PREDICTED.json exceeds 16384 bytes")
    doc = json.loads(data.decode("utf-8"), parse_constant=reject_constant)
    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json must contain an object")
    receipt = doc.get("receipt")
    if not isinstance(receipt, dict) or not nonempty(receipt.get("signature")):
        raise ValueError("Missing receipt.signature")
    if not (nonempty(doc.get("handle")) or nonempty(receipt.get("agent_id"))):
        raise ValueError("Missing handle or receipt.agent_id")
    order = doc.get("order")
    nonce = order.get("client_order_id") if isinstance(order, dict) else None
    if not isinstance(nonce, str) or not re.fullmatch(r"mf1:[a-z2-7]{40}", nonce):
        raise ValueError("Invalid order.client_order_id")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Destination file")
    args = parser.parse_args()
    source = Path(os.environ.get("MAKEFUN_BOT_DIR") or "/bot") / "PREDICTED.json"
    output = args.output or Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output") / "PREDICTED.json"
    try:
        try:
            data = validate_receipt(source)
        except FileNotFoundError:
            source = Path("PREDICTED.json")
            data = validate_receipt(source)
        if source.resolve() == output.resolve():
            return
        output.parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(dir=output.parent, delete=False)
        temp_path = Path(temp.name)
        try:
            with temp:
                temp.write(data)
            os.chmod(temp_path, 0o644)
            temp_path.replace(output)
        finally:
            temp_path.unlink(missing_ok=True)
    except (OSError, ValueError, RecursionError) as exc:
        parser.exit(1, f"PREDICTED.json: {exc}\n")


if __name__ == "__main__":
    main()
