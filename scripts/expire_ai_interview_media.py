"""Run daily. Dry run unless --apply is given. Only acts on expired local AI clips."""
import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.chdir(ROOT)


async def main(apply):
    from sqlalchemy import select
    from app.db.database import AsyncSessionLocal
    from app.core.config import settings
    from app.models.interview_recording import InterviewRecording as Clip
    from app.services.ai_interview_service import now
    from app.services.interview_media import private_path
    count=0
    async with AsyncSessionLocal() as db:
        while True:
            rows=(await db.scalars(select(Clip).where(Clip.storage_provider=="local",
                Clip.storage_bucket=="private", Clip.status=="COMPLETED", Clip.consent_version=="video-v1",
                Clip.expires_at<=now()).limit(100).with_for_update(skip_locked=True))).all()
            if not rows:
                break
            count+=len(rows)
            if not apply:
                print("Dry run. Eligible clips in first batch (up to 100):",count)
                return
            for row in rows:
                qid=uuid.UUID(Path(row.storage_key).stem)
                nonce=uuid.UUID(Path(row.storage_key).parent.name)
                if row.storage_key!=f"{row.company_id}/{row.session_id}/{nonce}/{qid}.webm":
                    raise RuntimeError("Invalid recording key")
                private_path(settings,row.storage_key).unlink(missing_ok=True)
                row.status="EXPIRED"
            await db.commit()
    print("Expired local clips",count)

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--apply",action="store_true")
    asyncio.run(main(p.parse_args().apply))
