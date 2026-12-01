from __future__ import annotations

from datetime import date, timedelta
import os
import time

import pandas as pd
import streamlit as st
import yfinance as yf

MIN_MARKET_CAP_KRW = 100_000_000_000
BATCH_SIZE = 80
BENCHMARKS = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11"}


def _set_krx_credentials() -> None:
    """Pass Streamlit Secrets to pykrx's supported environment variables."""
    try:
        krx_id, krx_pw = st.secrets["KRX_ID"], st.secrets["KRX_PW"]
    except Exception as exc:
        raise RuntimeError(
            "Streamlit Secrets에 KRX_ID와 KRX_PW가 모두 등록되어 있는지 확인해 주세요."
        ) from exc
    if not str(krx_id).strip() or not str(krx_pw).strip():
        raise RuntimeError("KRX_ID 또는 KRX_PW가 비어 있습니다. Streamlit Secrets를 확인해 주세요.")
    os.environ["KRX_ID"] = str(krx_id).strip()
    os.environ["KRX_PW"] = str(krx_pw).strip()


def _build_universe(as_of: date) -> tuple[pd.DataFrame, str]:
    _set_krx_credentials()
    try:
        from pykrx import stock
    except ImportError as exc:
        raise RuntimeError("pykrx가 설치되지 않았습니다. requirements.txt를 확인해 주세요.") from exc

    last_error = None
    for offset in range(11):
        day = (as_of - timedelta(days=offset)).strftime("%Y%m%d")
        parts = []
        try:
            for market in ("KOSPI", "KOSDAQ"):
                cap = stock.get_market_cap_by_ticker(day, market=market)
                if cap is None or cap.empty:
                    continue
                cap = cap.reset_index()
                cap = cap.rename(columns={cap.columns[0]: "ticker"})
                if "시가총액" not in cap.columns:
                    raise RuntimeError(
                        f"{market} 응답에 시가총액 열이 없습니다. 수신 열: {list(cap.columns)}"
                    )
                cap["market"] = market
                parts.append(cap[["ticker", "시가총액", "market"]])

            if not parts:
                last_error = RuntimeError(f"{day} 기준 시가총액 자료가 비어 있습니다.")
                continue

            universe = pd.concat(parts, ignore_index=True)
            universe["ticker"] = universe["ticker"].astype(str).str.zfill(6)
            universe["시가총액"] = pd.to_numeric(universe["시가총액"], errors="coerce")
            universe = universe.dropna(subset=["시가총액"])
            universe = universe[universe["시가총액"] >= MIN_MARKET_CAP_KRW].copy()
            universe["symbol"] = universe.apply(
                lambda r: f"{r['ticker']}.KS" if r["market"] == "KOSPI"
                else f"{r['ticker']}.KQ", axis=1
            )

            name_map = {}
            for market in ("KOSPI", "KOSDAQ"):
                try:
                    for ticker in stock.get_market_ticker_list(day, market=market):
                        name_map[ticker] = stock.get_market_ticker_name(ticker)
                except Exception:
                    pass
            universe["종목명"] = universe["ticker"].map(name_map).fillna(universe["ticker"])
            return universe.sort_values("시가총액", ascending=False).reset_index(drop=True), day
        except Exception as exc:
            last_error = exc

    raise RuntimeError(f"KRX 종목·시가총액 자료 조회 실패 (최근 11일): {last_error or '자료 없음'}")


@st.cache_data(ttl=3600, show_spinner=False)
def load_universe(as_of_iso: str):
    return _build_universe(date.fromisoformat(as_of_iso))


@st.cache_data(ttl=1800, show_spinner=False)
def download_daily_prices(symbols: tuple[str, ...], period: str = "12mo"):
    """Download daily OHLCV in batches; include KOSPI/KOSDAQ benchmarks."""
    all_symbols = list(dict.fromkeys([*symbols, *BENCHMARKS.values()]))
    result = {}

    for start in range(0, len(all_symbols), BATCH_SIZE):
        batch = all_symbols[start:start + BATCH_SIZE]
        raw = yf.download(
            tickers=batch, period=period, interval="1d", auto_adjust=False,
            group_by="ticker", threads=True, progress=False
        )
        if raw is None or raw.empty:
            continue

        if isinstance(raw.columns, pd.MultiIndex):
            level0 = set(raw.columns.get_level_values(0))
            level1 = set(raw.columns.get_level_values(1))
            for symbol in batch:
                if symbol in level0:
                    frame = raw[symbol].copy()
                elif symbol in level1:
                    frame = raw.xs(symbol, axis=1, level=1).copy()
                else:
                    continue
                required = {"Open", "High", "Low", "Close", "Volume"}
                if required.issubset(frame.columns):
                    result[symbol] = frame.dropna(subset=["Close"])
        elif len(batch) == 1:
            required = {"Open", "High", "Low", "Close", "Volume"}
            if required.issubset(raw.columns):
                result[batch[0]] = raw.dropna(subset=["Close"])

        time.sleep(0.15)

    return result


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    return 100 - (100 / (1 + rs))


def _cmf(frame: pd.DataFrame, period: int = 20) -> float | None:
    spread = (frame["High"] - frame["Low"]).replace(0, float("nan"))
    multiplier = (
        (frame["Close"] - frame["Low"] - (frame["High"] - frame["Close"])) / spread
    ).fillna(0)
    recent_volume = frame["Volume"].tail(period)
    denominator = recent_volume.sum()
    if pd.isna(denominator) or denominator <= 0:
        return None
    return float((multiplier.tail(period) * recent_volume).sum() / denominator)


def _obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    direction = close.diff().apply(lambda x: 1 if x > 0 else (-1 if x < 0 else 0))
    return (direction * volume).fillna(0).cumsum()


def _safe_return(series: pd.Series, bars: int) -> float | None:
    series = pd.to_numeric(series, errors="coerce").dropna()
    if len(series) <= bars:
        return None
    start, end = float(series.iloc[-bars - 1]), float(series.iloc[-1])
    if start == 0:
        return None
    return (end / start - 1) * 100


def _benchmark_returns(benchmark_frames: dict) -> dict:
    result = {}
    for market, symbol in BENCHMARKS.items():
        frame = benchmark_frames.get(symbol)
        if frame is None or frame.empty or "Close" not in frame:
            result[market] = {"20일": None, "60일": None}
        else:
            result[market] = {
                "20일": _safe_return(frame["Close"], 20),
                "60일": _safe_return(frame["Close"], 60),
            }
    return result


def analyze_stock(frame: pd.DataFrame, market: str, benchmark_returns: dict) -> dict | None:
    required = {"Open", "High", "Low", "Close", "Volume"}
    if frame is None or frame.empty or not required.issubset(frame.columns):
        return None

    df = frame.copy()
    for col in required:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(df) < 125:
        return None

    close, high, low, volume = df["Close"], df["High"], df["Low"], df["Volume"]
    ma5, ma20, ma60 = close.rolling(5).mean(), close.rolling(20).mean(), close.rolling(60).mean()
    latest = float(close.iloc[-1])
    if pd.isna(ma60.iloc[-1]) or pd.isna(ma20.iloc[-1]):
        return None

    ret5 = _safe_return(close, 5)
    ret20 = _safe_return(close, 20)
    ret60 = _safe_return(close, 60)
    rsi_value = _rsi(close).iloc[-1]
    rsi = float(rsi_value) if pd.notna(rsi_value) else None
    cmf20 = _cmf(df, 20)
    obv = _obv(close, volume)

    # Daily and weekly trend structure (weekly bars are built from daily OHLCV).
    weekly = df.resample("W-FRI").agg({
        "Open": "first", "High": "max", "Low": "min",
        "Close": "last", "Volume": "sum"
    }).dropna(subset=["Close"])
    weekly_ma20 = weekly["Close"].rolling(20).mean()
    weekly_ok = (
        len(weekly) >= 25
        and pd.notna(weekly_ma20.iloc[-1])
        and weekly["Close"].iloc[-1] > weekly_ma20.iloc[-1]
        and weekly_ma20.iloc[-1] > weekly_ma20.iloc[-5]
    )

    trend_score = 0
    trend_score += 5 if latest > ma60.iloc[-1] else 0
    trend_score += 5 if ma20.iloc[-1] > ma60.iloc[-1] else 0
    trend_score += 4 if ma60.iloc[-1] > ma60.iloc[-6] else 0
    trend_score += 3 if weekly_ok else 0
    trend_score += 3 if latest > ma20.iloc[-1] else 0

    # Price/volume structure.
    prior_20_high = float(high.shift(1).tail(20).max())
    prior_60_high = float(high.shift(1).tail(60).max())
    high_60 = float(high.tail(60).max())
    drawdown_60 = (latest / high_60 - 1) * 100 if high_60 else None
    distance_ma20 = (latest / float(ma20.iloc[-1]) - 1) * 100
    distance_ma60 = (latest / float(ma60.iloc[-1]) - 1) * 100

    vol5 = float(volume.tail(5).mean())
    vol20 = float(volume.tail(20).mean())
    vol60 = float(volume.tail(60).mean())
    volume_ratio_5_20 = vol5 / vol20 if vol20 > 0 else None
    volume_ratio_20_60 = vol20 / vol60 if vol60 > 0 else None

    # OBV trend and CMF are proxies, not proof of institutional accumulation.
    obv_recent = float(obv.tail(5).mean())
    obv_prior = float(obv.iloc[-25:-5].mean())
    obv_improving = obv_recent > obv_prior
    cmf_positive = cmf20 is not None and cmf20 > 0

    last20 = df.tail(20)
    daily_change = last20["Close"].diff()
    up_days = last20.loc[daily_change > 0, "Volume"].mean()
    down_days = last20.loc[daily_change < 0, "Volume"].mean()
    down_volume_light = (
        pd.notna(up_days) and pd.notna(down_days) and down_days < up_days
    )

    # Market-relative strength against the corresponding broad index.
    market_ret = benchmark_returns.get(market, {})
    rs20 = (
        ret20 - market_ret["20일"]
        if ret20 is not None and market_ret.get("20일") is not None else None
    )
    rs60 = (
        ret60 - market_ret["60일"]
        if ret60 is not None and market_ret.get("60일") is not None else None
    )
    relative_strength_score = 0
    relative_strength_score += 8 if rs20 is not None and rs20 > 0 else 0
    relative_strength_score += 7 if rs60 is not None and rs60 > 0 else 0

    # A: strong prior trend, controlled pullback, and drying selling volume.
    pullback_score = 0
    pullback_score += 7 if drawdown_60 is not None and -15 <= drawdown_60 <= -4 else 0
    pullback_score += 5 if min(abs(distance_ma20), abs(distance_ma60)) <= 4 else 0
    pullback_score += 4 if latest >= ma60.iloc[-1] * 0.97 else 0
    pullback_score += 4 if down_volume_light else 0
    pullback_score += 3 if volume_ratio_5_20 is not None and volume_ratio_5_20 < 0.85 else 0
    a_score = min(100, trend_score * 2 + pullback_score * 2 + relative_strength_score)

    a_condition = (
        trend_score >= 12
        and drawdown_60 is not None and -16 <= drawdown_60 <= -3
        and min(abs(distance_ma20), abs(distance_ma60)) <= 5
        and (down_volume_light or (volume_ratio_5_20 is not None and volume_ratio_5_20 < 0.9))
    )

    # B: sideways base, contracting volume, improving OBV/CMF.
    range20 = (float(high.tail(20).max()) / float(low.tail(20).min()) - 1) * 100
    range60 = (float(high.tail(60).max()) / float(low.tail(60).min()) - 1) * 100
    range_compressed = range20 <= 12 and (range60 <= 0 or range20 <= range60 * 0.55)
    b_score = 0
    b_score += 5 if range_compressed else 0
    b_score += 5 if volume_ratio_20_60 is not None and volume_ratio_20_60 < 0.85 else 0
    b_score += 5 if obv_improving else 0
    b_score += 5 if cmf_positive else 0
    b_score += relative_strength_score
    b_condition = (
        range_compressed
        and volume_ratio_20_60 is not None and volume_ratio_20_60 < 0.95
        and (obv_improving or cmf_positive)
        and (rs20 is None or rs20 > -3)
    )
    b_score = min(100, b_score * 3)

    # C: tight consolidation close to resistance; separate confirmed breakout flag.
    resistance_gap = (prior_20_high / latest - 1) * 100 if latest > 0 else None
    near_resistance = resistance_gap is not None and -1.5 <= resistance_gap <= 4.0
    consolidation = range20 <= 15 and (
        volume_ratio_20_60 is not None and volume_ratio_20_60 <= 1.05
    )
    breakout_volume = volume_ratio_5_20 is not None and volume_ratio_5_20 >= 1.3
    breakout_confirmed = (
        latest > prior_20_high and breakout_volume
        and latest > ma20.iloc[-1]
    )
    c_score = 0
    c_score += 7 if near_resistance else 0
    c_score += 5 if consolidation else 0
    c_score += 4 if latest > ma20.iloc[-1] else 0
    c_score += 4 if relative_strength_score >= 8 else 0
    c_score += 5 if breakout_volume else 0
    c_score = min(100, c_score * 4)
    c_condition = (
        (near_resistance and consolidation and latest > ma20.iloc[-1])
        or breakout_confirmed
    )

    # Avoid disguising a stretched move as a fresh setup.
    overheated = (
        (rsi is not None and rsi >= 78)
        or distance_ma20 >= 12
        or (ret5 is not None and ret5 >= 25)
    )
    overheat_reason = []
    if rsi is not None and rsi >= 78:
        overheat_reason.append("RSI 과열")
    if distance_ma20 >= 12:
        overheat_reason.append("20일선 이격 과다")
    if ret5 is not None and ret5 >= 25:
        overheat_reason.append("5일 급등")

    # Composite score is for sorting only; type flags remain independent.
    total_score = round(
        trend_score + pullback_score + b_score * 0.25
        + relative_strength_score + (10 if breakout_confirmed else 0)
    )
    return {
        "종합점수": min(100, total_score),
        "A_조정재반등": bool(a_condition),
        "A점수": int(a_score),
        "B_매집선행": bool(b_condition),
        "B점수": int(b_score),
        "C_돌파직전": bool(c_condition),
        "C점수": int(c_score),
        "돌파확인": bool(breakout_confirmed),
        "과열주의": bool(overheated),
        "과열사유": ", ".join(overheat_reason) if overheat_reason else "",
        "추세점수": int(trend_score),
        "상대강도점수": int(relative_strength_score),
        "20일 시장초과수익(%)": rs20,
        "60일 시장초과수익(%)": rs60,
        "종가": latest,
        "등락률(5일, %)": ret5,
        "등락률(20일, %)": ret20,
        "60일 고점대비(%)": drawdown_60,
        "MA20 대비(%)": distance_ma20,
        "MA60 대비(%)": distance_ma60,
        "20일 거래량/60일 거래량": volume_ratio_20_60,
        "5일 거래량/20일 거래량": volume_ratio_5_20,
        "RSI(14)": rsi,
        "CMF(20)": cmf20,
        "OBV 개선": bool(obv_improving),
        "하락일 거래량 감소": bool(down_volume_light),
        "20일 가격변동폭(%)": range20,
    }


def _show_candidate_table(frame: pd.DataFrame, label: str, key: str) -> None:
    st.subheader(label)
    if frame.empty:
        st.info("현재 조건에 해당하는 종목이 없습니다. 기준을 완화하거나 다른 날짜를 선택해 보세요.")
        return
    st.caption(f"{len(frame):,}개 종목 · 과열주의 종목은 별도 표시됩니다.")
    st.dataframe(frame, use_container_width=True, hide_index=True)
    st.download_button(
        f"{label} CSV 다운로드",
        frame.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{key}_{date.today():%Y%m%d}.csv",
        mime="text/csv",
        key=f"download_{key}",
    )


def render_stock_scanner() -> None:
    st.header("8. 코스피·코스닥 패턴별 종목 스캐너")
    st.write(
        "시가총액 1,000억 원 이상 종목을 일봉·주봉으로 분석해 "
        "상승 후 조정, 매집 선행 가능성, 돌파 직전 패턴을 각각 분류합니다."
    )
    as_of = st.date_input(
        "스캐너 기준 날짜", value=date.today(), max_value=date.today(), key="scanner_date_v2"
    )
    min_total = st.slider(
        "전체 결과 최소 종합점수", 20, 80, 45, 5, key="scanner_min_total_v2"
    )
    st.caption(
        "무료 공개 시세는 지연·누락될 수 있습니다. OBV·CMF와 거래량은 "
        "기관·외국인의 매집을 증명하지 않습니다."
    )

    if not st.button("전체 종목 스캔 시작", type="primary", key="run_stock_scanner_v2"):
        st.info("기준 날짜와 점수를 선택한 뒤 스캔을 시작해 주세요.")
        return

    try:
        with st.spinner("KRX 종목 목록과 시가총액 조회 중..."):
            universe, actual_day = load_universe(as_of.isoformat())
        if universe.empty:
            st.warning("시가총액 1,000억 원 이상 대상 종목이 없습니다.")
            return

        st.info(f"종목 기준일: {actual_day} · 분석 대상: {len(universe):,}개")
        with st.spinner("일봉 데이터 및 시장 대비 상대강도 분석 중..."):
            prices = download_daily_prices(tuple(universe["symbol"].tolist()))
        # Respect the selected analysis date for both stocks and benchmark indices.
        cutoff = pd.Timestamp(as_of)
        for symbol, frame in list(prices.items()):
            if frame is not None and not frame.empty:
                index = pd.to_datetime(frame.index)
                if getattr(index, "tz", None) is not None:
                    index = index.tz_localize(None)
                frame = frame.copy()
                frame.index = index
                prices[symbol] = frame.loc[frame.index.date <= as_of]

        benchmark_returns = _benchmark_returns(prices)

        records = []
        for row in universe.itertuples(index=False):
            metrics = analyze_stock(prices.get(row.symbol), row.market, benchmark_returns)
            if metrics is not None:
                records.append({
                    "종목명": row.종목명,
                    "종목코드": row.ticker,
                    "시장": row.market,
                    "시가총액(억원)": round(row.시가총액 / 100_000_000),
                    **metrics,
                })

        if not records:
            st.error("분석 가능한 가격 데이터가 없습니다. Yahoo Finance 데이터 상태를 확인해 주세요.")
            return

        result = pd.DataFrame(records)
        result = result[result["종합점수"] >= min_total].copy()
        result = result.sort_values(
            ["종합점수", "시가총액(억원)"], ascending=[False, False]
        )

        a_frame = result[result["A_조정재반등"]].sort_values(
            ["A점수", "종합점수"], ascending=False
        )
        b_frame = result[result["B_매집선행"]].sort_values(
            ["B점수", "종합점수"], ascending=False
        )
        c_frame = result[result["C_돌파직전"]].sort_values(
            ["C점수", "종합점수"], ascending=False
        )
        overheated = result[result["과열주의"]]
        all_types = result[
            result[["A_조정재반등", "B_매집선행", "C_돌파직전"]].any(axis=1)
        ]

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("분석 완료", f"{len(records):,}개")
        m2.metric("A 조정·재반등", f"{len(a_frame):,}개")
        m3.metric("B 매집 선행", f"{len(b_frame):,}개")
        m4.metric("C 돌파 직전", f"{len(c_frame):,}개")

        st.caption(
            "한 종목이 여러 패턴 조건을 충족하면 각 유형에 중복 표시됩니다. "
            "유형별 점수는 서로 다른 조건을 평가하므로 단순 합산해 비교하지 마세요."
        )
        tab_a, tab_b, tab_c, tab_all = st.tabs([
            "A 상승 후 조정·재반등",
            "B 매집 선행 가능성",
            "C 돌파 직전",
            "전체·과열 확인",
        ])
        with tab_a:
            _show_candidate_table(a_frame, "A. 상승 추세 속 조정·재반등", "pattern_A_pullback")
        with tab_b:
            _show_candidate_table(b_frame, "B. 횡보·거래량 수축·흐름 개선", "pattern_B_base")
        with tab_c:
            _show_candidate_table(c_frame, "C. 저항선 접근·돌파 시도", "pattern_C_breakout")
        with tab_all:
            st.subheader("세 유형 중 하나 이상에 해당하는 종목")
            _show_candidate_table(all_types, "전체 패턴 후보", "pattern_all")
            st.subheader("과열 주의")
            if overheated.empty:
                st.info("현재 종합점수 기준 결과 중 과열주의 종목은 없습니다.")
            else:
                st.dataframe(
                    overheated[["종목명", "시장", "종합점수", "과열사유",
                                "등락률(5일, %)", "MA20 대비(%)", "RSI(14)"]],
                    use_container_width=True, hide_index=True
                )

        st.warning(
            "주의: Yahoo Finance의 OHLCV는 공식 거래소 실시간 데이터가 아닙니다. "
            "시장 대비 수익률은 코스피·코스닥 지수와 비교한 단순 상대강도입니다. "
            "외국인·기관 실제 순매수 데이터는 아직 연결되지 않았습니다. "
            "이 결과는 관찰 후보 분류용이며 매수 추천이나 수익 예측이 아닙니다."
        )

    except Exception as exc:
        st.error(f"스캔 실패: {exc}")
