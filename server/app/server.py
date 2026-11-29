"""食贴 AI 后端（FastAPI）：给 iOS App 的「管家」用。

    python -m uvicorn app.server:app --host 0.0.0.0 --port 8765

POST /api/agent   一轮对话。请求体：
    {"messages": [{"role": "user"|"assistant", "content": "…", "image_ids": ["img1"]}, …],
     "images": {"img1": "data:image/jpeg;base64,…"},          # 只放这一轮新发的图
     "context": {"today", "now", "member_id", "members", "memories", "records", "fridge"}}
  返回 text/event-stream，每行 `data: {事件 JSON}`，事件类型见 mealagent/butler/agent.py。
GET  /api/health  健康检查

服务器不保存任何用户数据：饮食记录、记忆、冰箱都由 App 每次随请求带上来。
设置环境变量 APP_TOKEN 后，请求头必须带 X-App-Token（防止别人用你的 DeepSeek 额度）。
"""
from __future__ import annotations

import json
import os
import threading

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from mealagent import config
from mealagent.butler import agent

app = FastAPI(title="食贴 Meal Sticker AI")
TOKEN = os.getenv("APP_TOKEN", "")


@app.exception_handler(Exception)
async def _err(request, exc):
    import traceback
    traceback.print_exc()
    return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)


@app.on_event("startup")
def _warm():
    """后台预热菜谱和指南索引（第一次要加载向量模型），这样第一条消息不会卡很久。"""
    def go():
        try:
            from mealagent.agent.tools import guide_db, recipe_db
            recipe_db()
            guide_db()
            print("索引已就绪")
        except Exception as e:  # noqa: BLE001
            print("预热失败：", e)
    threading.Thread(target=go, daemon=True).start()


@app.get("/")
@app.get("/api/health")
def health():
    return {"ok": True, "model": config.DEEPSEEK_MODEL, "key": bool(config.DEEPSEEK_API_KEY), "auth": bool(TOKEN)}


@app.post("/api/resolve")
async def resolve_link(request: Request):
    """粘贴的抖音 / 小红书 / B 站分享文字 → 视频直链、文案、封面（视频由手机自己下载）。"""
    from mealagent.butler import linkimport
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0]
    if not linkimport.rate_ok(ip):
        raise HTTPException(429, "太频繁了，过一分钟再试")
    body = await request.json()
    import asyncio
    linkimport.DEBUG.clear()
    try:
        out = await asyncio.to_thread(linkimport.resolve, str(body.get("text") or "")[:2000])
        return {**out, **({"debug": linkimport.DEBUG} if body.get("debug") else {})}
    except linkimport.LinkError as e:
        return JSONResponse({"error": str(e), **({"debug": linkimport.DEBUG} if body.get("debug") else {})}, status_code=422)


@app.post("/api/agent")
async def chat(request: Request, x_app_token: str = Header(default=""), x_deepseek_key: str = Header(default="")):
    # 用服务器自己的 Key 时必须带口令；App 带了自己的 Key 就用它的额度，不需要口令
    if TOKEN and x_app_token != TOKEN and not x_deepseek_key:
        raise HTTPException(401, "token 不对")
    body = await request.json()

    key = x_deepseek_key.strip()

    def events():
        # agent 在单独的线程里跑：这一轮用的 Key 放在这个线程的 contextvar 里，工具线程会复制过去
        import queue
        from mealagent.llm import request_key
        q: queue.Queue = queue.Queue()

        def produce():
            request_key.set(key)
            try:
                for ev in agent.run(body):
                    q.put(ev)
            finally:
                q.put(None)

        threading.Thread(target=produce, daemon=True).start()
        while (ev := q.get()) is not None:
            yield "data: " + json.dumps(ev, ensure_ascii=False, default=str) + "\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
