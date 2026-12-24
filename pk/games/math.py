import asyncio
import random

from pk.base import BaseGame, winner


def _math_question():
    op = random.choice("+-×")
    if op == "+":
        x, y = random.randint(12, 89), random.randint(12, 89)
        ans = x + y
    elif op == "-":
        x = random.randint(30, 99)
        y = random.randint(11, x - 5)
        ans = x - y
    else:
        x, y = random.randint(3, 9), random.randint(6, 19)
        ans = x * y
    opts = {ans}
    for d in random.sample([1, 2, 10, -1, -2, -10, 11, -11, 9, -9], 10):
        if len(opts) == 4:
            break
        if ans + d > 0:
            opts.add(ans + d)
    opts = list(opts)
    random.shuffle(opts)
    return f"{x} {op} {y} = ?", opts, opts.index(ans)


def _term(c, n):
    """c·xⁿ 寫成 3x²、x、5 這種樣子。"""
    return (str(c) if c != 1 or n == 0 else "") + ("x" + ("" if n == 1 else "⁰¹²³⁴⁵"[n]) if n else "")


def _diff_question():
    """簡單的微分：axⁿ、ax + b、x² + bx。錯的選項是常見的算錯方式。"""
    kind = random.choice(("power", "power", "line", "square"))
    a, b, n = random.randint(2, 9), random.randint(2, 9), random.randint(2, 4)
    if kind == "power":
        a = random.randint(1, 5)
        q, ans = _term(a, n), _term(a * n, n - 1)
        wrong = {_term(a * n, n), _term(a, n - 1), _term(a + n, n - 1), _term(a * n, n - 2), _term(a * n, n + 1)}
    elif kind == "line":
        q, ans = f"{a}x + {b}", str(a)
        wrong = {f"{a}x", str(b), str(a + b), "0"}
    else:
        q, ans = f"x² + {b}x", f"2x + {b}"
        wrong = {"2x", f"x + {b}", str(b), f"2x² + {b}"}
    opts = [ans, *random.sample(sorted(wrong - {ans}), 3)]
    random.shuffle(opts)
    return f"微分 {q}", opts, opts.index(ans)


class MathGame(BaseGame):
    """搶答心算：同一題四選一，先答對得 1 分；答錯這題就不能再答。"""
    key = "math"
    title = "搶答心算"
    tag = "計算"
    LENGTH_FMT = "共 {} 題"
    how = "加減乘和簡單微分，搶先按對答案"
    win = "先按對拿 1 分，按錯這題就不能再按"
    order = 40
    TOTAL_Q = 10
    SETTING = {"attr": "TOTAL_Q", "label": "題數", "fmt": "{} 題", "default": 10, "min": 3, "max": 30}
    Q_TIME = 10.0
    REVEAL = 1.8
    CLIENT_JS = r"""
  let answered = 0;
  G.math = {
    label: s => s.q_no ? `第 ${s.q_no}/${s.total_q} 題` : '準備…',
    panels(s) {
      const p = {};
      for (const k of ['A', 'B']) {
        let sub = '';
        if (s.q_winner === k) sub = '答對 ✓';
        else if (s.wrong[k]) sub = '答錯 ✗';
        p[k] = {big: `${s.points[k]} 分`, sub};
      }
      return p;
    },
    round(s) {
      const over = s.phase === 'reveal';
      return Object.fromEntries(['A', 'B'].filter(k => over || s.wrong[k]).map(k =>
        [k, [over && s.q_winner === k, s.wrong[k] ? '答錯' : s.q_winner === k ? '搶到 1 分' : s.q_winner ? '慢了一步' : '沒作答']]));
    },
    render(s) {
      if (s.phase !== 'question' && s.phase !== 'reveal') {
        if (s.phase === 'done') stage.innerHTML = '';
        return;
      }
      if (changed('q_no', 'phase') || !$('opts')) {
        stage.innerHTML = `<div class="mq">${esc(s.question)}</div><div class="opts" id="opts">` +
          s.options.map((o, i) => `<button type="button" class="opt" data-i="${i}">${o}</button>`).join('') + '</div>';
        if (side) $('opts').addEventListener('pointerdown', e => {
          const b = e.target.closest('.opt');
          if (!b || !st || st.phase !== 'question' || answered === st.q_no || st.wrong[side] || st.q_winner) return;
          e.preventDefault();
          answered = st.q_no; b.classList.add('chosen'); send({a: 'ans', i: +b.dataset.i}); buzz(15);
          G.math.render(st);
        });
      }
      const mine = side && (answered === s.q_no || s.wrong[side]);
      // 選錯馬上亮紅燈：大螢幕和觀眾看得到兩個人的，選手自己的手機先只看到自己的。綠燈等這題結束，另一個人才不會先看到答案
      const bad = ['A', 'B'].filter(k => s.wrong[k] && (!side || side === k || s.phase === 'reveal')).map(k => s.picks[k]);
      document.querySelectorAll('#opts .opt').forEach((b, i) => {
        b.disabled = !side || s.phase !== 'question' || mine || !!s.q_winner;
        b.classList.toggle('correct', s.phase === 'reveal' && i === s.answer);
        b.classList.toggle('wrong', bad.includes(i));
      });
      let info = $('qinfo');
      if (!info) { info = document.createElement('div'); info.id = 'qinfo'; info.className = 'qinfo'; stage.appendChild(info); }
      info.textContent = s.phase === 'reveal'
        ? (s.q_winner ? `${NAMES[s.q_winner]} 搶到 1 分！` : '沒人答對')
        : (side && s.wrong[side] ? '答錯了，等下一題…' : (side && answered === s.q_no ? '已作答…' : ''));
    },
  };
"""

    def __init__(self, rnd, hub):
        super().__init__(rnd, hub)
        self.points = {"A": 0, "B": 0}
        self.q_no = 0
        self.question, self.options, self.answer = "", [], -1
        self.asked = set()
        self.wrong = {"A": False, "B": False}
        self.picks = {}                   # 選錯的那個選項：{"A": 2}
        self.q_winner = None

    def public(self):
        d = {"points": self.points, "q_no": self.q_no, "question": self.question,
             "options": self.options, "wrong": self.wrong, "picks": self.picks, "q_winner": self.q_winner,
             "total_q": self.TOTAL_Q}
        if self.phase == "reveal":
            d["answer"] = self.answer
        return d

    def handle(self, side, data):
        if data.get("a") != "ans" or self.phase != "question" or self.q_winner or self.wrong[side]:
            return
        try:
            i = int(data.get("i"))
        except (TypeError, ValueError):
            return
        if i == self.answer:
            self.q_winner = side
            self.points[side] += 1
        else:
            self.wrong[side] = True
            self.picks[side] = i
        self.mark()

    async def run(self):
        await self.countdown()
        while self.q_no < self.TOTAL_Q:
            self.q_no += 1
            while not self.question or self.question in self.asked:      # 同一場不出重複的題目
                self.question, self.options, self.answer = _math_question() if self.q_no % 3 else _diff_question()      # 每三題一題微分
            self.asked.add(self.question)
            self.wrong = {"A": False, "B": False}
            self.picks = {}
            self.q_winner = None
            await self.set_phase("question", self.Q_TIME)
            await self.wait(lambda: self.q_winner or all(self.wrong.values()), self.Q_TIME)
            await self.set_phase("reveal", self.REVEAL)
            await asyncio.sleep(self.REVEAL)
        await self.set_phase("done")

    def outcome(self):
        a, b = self.points["A"], self.points["B"]
        return winner(a, b), a, b, f"{a} 分 : {b} 分"


if __name__ == "__main__":          # python3 -m pk.games.math：把微分題真的算一遍，正確答案只有一個、選項不重複
    import re
    val = lambda t, x: sum(int(c or 1) * x ** (("⁰¹²³⁴⁵".index(p) if p else 1) if v else 0)
                           for c, v, p in (re.fullmatch(r"(\d*)(x?)([⁰¹²³⁴⁵]?)", w).groups() for w in t.split(" + ")))
    kinds = set()
    for _ in range(20000):
        q, opts, i = _diff_question()
        f = q.removeprefix("微分 ")
        slope = [(val(f, x + 1e-5) - val(f, x - 1e-5)) / 2e-5 for x in (1.3, 2.7)]
        right = [all(abs(val(o, x) - d) < 1e-3 for x, d in zip((1.3, 2.7), slope)) for o in opts]
        assert len(set(opts)) == 4 and right == [k == i for k in range(4)], (q, opts, i)
        kinds.add(q)
    print("微分題", len(kinds), "種，答案都對")
