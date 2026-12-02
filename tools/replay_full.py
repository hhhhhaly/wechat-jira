"""全量重放入口：独立进程，逐消息进度输出到 stderr。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv(override=True)
os.environ["OBSIDIAN_ENABLED"] = "false"
os.environ["OBSIDIAN_AUTO_SYNC"] = "false"

import asyncio
from app.db import SessionLocal
from app.services import rebuild_requirements


async def main():
    db = SessionLocal()
    try:
        result = await rebuild_requirements(db)
        print("重放完成:", result, flush=True)
    finally:
        db.close()


asyncio.run(main())
