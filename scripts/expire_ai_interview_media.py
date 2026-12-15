"""Run daily. Dry run unless --apply is given. Only acts on expired local AI clips."""
import argparse
import asyncio
import os
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.chdir(ROOT)


async def main(apply):
    from app.db.database import AsyncSessionLocal
    from app.services.interview_media import expire_recordings

    async with AsyncSessionLocal() as db:
        count = await expire_recordings(db, apply=apply)
    print("Expired local clips" if apply else "Dry run. Eligible local clips", count)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--apply",action="store_true")
    asyncio.run(main(p.parse_args().apply))
