"""时钟：过了零点、换了天、电脑自己睡过去又醒了，都算一件事。现在几点每轮都会告诉它，不用在这里报。"""
import time

WEEK = "一二三四五六日"


class Input:
    def __init__(self, c, root):
        self.last = None

    def poll(self, now):
        last, self.last = self.last, now
        if last is None:
            return
        if now - last > 600:
            yield {"src": "时钟", "text": f"电脑停了 {int((now - last) / 60)} 分钟，中间的事没看到", "weight": 2, "why": "断片"}
        a, b = time.localtime(last), time.localtime(now)
        if a.tm_yday != b.tm_yday:
            yield {"src": "时钟", "text": f"过了零点，今天是 {time.strftime('%m月%d日', b)}，周{WEEK[b.tm_wday]}", "weight": 0}
