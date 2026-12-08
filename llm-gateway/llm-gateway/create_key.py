"""Create an API key:  python create_key.py <name> --rpm 60"""
import argparse

from app import db

parser = argparse.ArgumentParser()
parser.add_argument("name", help="who the key is for, e.g. rag-backend or demo-client")
parser.add_argument("--rpm", type=int, default=30, help="allowed requests per minute")
args = parser.parse_args()

raw = db.create_key(args.name, args.rpm)
print(f"\nAPI key for '{args.name}' ({args.rpm} req/min):\n\n  {raw}\n")
print("Copy it now. Only a hash is stored, so it cannot be shown again.")
