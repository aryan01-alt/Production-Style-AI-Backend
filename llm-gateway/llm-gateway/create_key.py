"""Create an API key.

    python create_key.py rag-backend --rpm 1000
    python create_key.py partner --rpm 30 --role demo --expires-hours 48 --max-requests 200
"""
import argparse
import time

from app import db

parser = argparse.ArgumentParser()
parser.add_argument("name", help="who the key is for, e.g. rag-backend or demo-client")
parser.add_argument("--rpm", type=int, default=30, help="allowed requests per minute")
parser.add_argument("--role", choices=["full", "demo"], default="full",
                    help="full = everything, demo = read-only (cannot delete or use /v1/chat)")
parser.add_argument("--expires-hours", type=float, default=None, help="key stops working after this many hours")
parser.add_argument("--max-requests", type=int, default=None, help="total requests the key may make")
args = parser.parse_args()

expires = time.time() + args.expires_hours * 3600 if args.expires_hours else None
raw = db.create_key(args.name, args.rpm, role=args.role, expires_at=expires, max_requests=args.max_requests)
print(f"\nAPI key for '{args.name}' (role {args.role}, {args.rpm} req/min):\n\n  {raw}\n")
print("Copy it now. Only a hash is stored, so it cannot be shown again.")
