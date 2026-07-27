"""
Replit 무료 호스팅에서 봇이 잠들지 않도록 하기 위한 미니 웹서버.
UptimeRobot 같은 외부 서비스가 이 웹서버에 주기적으로 접속(ping)하면
Replit이 "사용 중"이라고 판단해서 봇을 계속 켜둔 상태로 유지해줍니다.
"""

from flask import Flask
from threading import Thread

app = Flask("")


@app.route("/")
def home():
    return "봇이 살아있어요!"


def run():
    app.run(host="0.0.0.0", port=8080)


def keep_alive():
    t = Thread(target=run)
    t.start()
