class LiveGame:
    """現場對決：沒有手機引擎，由主持人公布勝負。"""
    key = "live"
    title = "現場對決"
    LENGTH_FMT = "依現場規則"
    how = "兩個人到前面，當場比一場"
    win = "主持人宣布誰贏"
    team = False
    engine = False
    order = 90
    CLIENT_JS = ""
