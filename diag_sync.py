"""诊断同步卡点：20 秒后自动打印卡住的代码位置。"""
import faulthandler, sys

faulthandler.dump_traceback_later(20, exit=False)
faulthandler.dump_traceback_later(60, exit=False)

print("step1: 导入模块...", flush=True)
from app.attachment_sync import sync_wechat_attachment_files
from app.db import SessionLocal
print("step2: 导入完成", flush=True)

db = SessionLocal()
print("step3: 会话已建", flush=True)

print("step4: 开始同步（若 20/60 秒后打印堆栈，即为卡点）...", flush=True)
result = sync_wechat_attachment_files(db)
print("RESULT:", result, flush=True)
faulthandler.cancel_dump_traceback_later()
