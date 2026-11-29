#!/usr/bin/env python3
import argparse
import glob
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

FIN_TZ = ZoneInfo("Europe/Helsinki")
SPOT_FILE = "spot_tuntihinnat.json"
SPOT_15M_FILE = "spot_15min.json"
OIL_FILE = "oljy_hinnat.json"


def clean_price(val, decimals=2):
    num = round(float(val), decimals)
    if num == 0:
        return 0.0  # Poistaa -0.0-arvot JSONista
    return num


def fetch_json(url, headers=None, data=None):
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    }
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code}: {err_body[:300]}") from e


def build_from_local_csv():
    csv_files = sorted(glob.glob("*.csv"))
    if not csv_files:
        return None, None
    csv_path = csv_files[0]
    print(f"Luetaan pohjadata paikallisesta CSV-tiedostosta: {csv_path}")
    hourly_buckets = {}
    q15_map = {}
    with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            parts = line.strip().split(";")
            if len(parts) < 2:
                continue
            try:
                dt = datetime.strptime(parts[0].strip(), "%d.%m.%Y %H:%M:%S")
                val = float(parts[1].strip().replace(",", "."))
                hr_dt = dt.replace(minute=0, second=0, microsecond=0)
                hourly_buckets.setdefault(hr_dt, []).append(val)
                q15_map[dt.replace(second=0, microsecond=0)] = clean_price(val, 2)
            except ValueError:
                continue
    if not hourly_buckets:
        return None, None
    min_dt = min(hourly_buckets.keys())
    max_dt = max(hourly_buckets.keys())
    prices = []
    cur = min_dt
    while cur <= max_dt:
        vals = hourly_buckets.get(cur)
        if vals:
            prices.append(clean_price(sum(vals) / len(vals), 2))
        else:
            prices.append(prices[-1] if prices else 8.0)
        cur += timedelta(hours=1)
    hourly_obj = {
        "start": min_dt.strftime("%Y-%m-%dT%H:%M:%S"),
        "resolution": "1h",
        "prices": prices,
    }
    return hourly_obj, q15_map


def fetch_sahkotin_range(start_dt, end_dt):
    """Hakee 15 min pörssisähköhinnat (sis. ALV, snt/kWh) Sähkötin API:sta."""
    q15_map = {}
    cur_start = start_dt
    while cur_start < end_dt:
        cur_end = min(cur_start + timedelta(days=60), end_dt)
        s_utc = urllib.parse.quote(cur_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        e_utc = urllib.parse.quote(cur_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        url = f"https://sahkotin.fi/prices?quarter&fix&vat&start={s_utc}&end={e_utc}"
        try:
            res = fetch_json(url)
            for item in res.get("prices", []):
                dt_utc = datetime.fromisoformat(item["date"].replace("Z", "+00:00"))
                dt_fin = dt_utc.astimezone(FIN_TZ).replace(second=0, microsecond=0)
                # Hyväksytään vain 15 minuutin rajat
                if dt_fin.minute % 15 != 0:
                    continue
                val = clean_price(item["value"], 2)
                q15_map[dt_fin.replace(tzinfo=None)] = val
        except Exception as e:
            print(f"Varoitus haettaessa Sähkötin-jaksoa {s_utc} -> {e_utc}: {e}")
        cur_start = cur_end
    return q15_map


def fetch_porssisahko_v2():
    """Hakee uusimmat 15 min pörssisähköhinnat (sis. ALV, snt/kWh) Pörssisähkö.net v2 API:sta."""
    q15_map = {}
    try:
        latest_res = fetch_json("https://api.porssisahko.net/v2/latest-prices.json")
        for item in latest_res.get("prices", []):
            dt_utc = datetime.fromisoformat(item["startDate"].replace("Z", "+00:00"))
            dt_fin = dt_utc.astimezone(FIN_TZ).replace(second=0, microsecond=0)
            if dt_fin.minute % 15 != 0:
                continue
            val = clean_price(item["price"], 2)
            q15_map[dt_fin.replace(tzinfo=None)] = val
        print(f"Pörssisähkö.net v2 palautti {len(q15_map)} varttihintaa.")
    except Exception as e:
        print(f"Huom: porssisahko.net v2 -haku ohitettiin ({e})")
    return q15_map


def derive_hourly_from_q15(q15_map):
    """Laskee tuntikeskiarvot deduplikoitujen varttihintojen perusteella."""
    hourly_buckets = {}
    for dt_naive, val in q15_map.items():
        hr_naive = dt_naive.replace(minute=0, second=0, microsecond=0)
        hourly_buckets.setdefault(hr_naive, []).append(val)
    return {
        hr: clean_price(sum(vals) / len(vals), 2)
        for hr, vals in hourly_buckets.items()
        if vals
    }


def update_spot_prices(backfill_15m=False):
    old_spot_data = None
    old_15m_data = None

    if os.path.exists(SPOT_FILE):
        try:
            with open(SPOT_FILE, "r", encoding="utf-8") as f:
                old_spot_data = json.load(f)
        except Exception as e:
            print(f"Virhe luettaessa {SPOT_FILE}: {e}")

    if os.path.exists(SPOT_15M_FILE):
        try:
            with open(SPOT_15M_FILE, "r", encoding="utf-8") as f:
                old_15m_data = json.load(f)
        except Exception as e:
            print(f"Virhe luettaessa {SPOT_15M_FILE}: {e}")

    need_csv = (
        not old_spot_data
        or not old_spot_data.get("prices")
        or not old_15m_data
        or not old_15m_data.get("prices")
    )
    csv_hourly, csv_q15_map = build_from_local_csv() if need_csv else (None, None)

    if old_spot_data and old_spot_data.get("prices"):
        spot_data = {
            "start": old_spot_data.get("start", "2021-01-01T01:00:00"),
            "resolution": old_spot_data.get("resolution", "1h"),
            "prices": list(old_spot_data["prices"]),
            "updated": old_spot_data.get("updated"),
        }
    elif csv_hourly:
        spot_data = csv_hourly
    else:
        spot_data = {"start": "2021-01-01T01:00:00", "resolution": "1h", "prices": []}

    prices = spot_data["prices"]
    start_str = spot_data.get("start", "2021-01-01T01:00:00")
    start_naive = datetime.fromisoformat(start_str).replace(tzinfo=None)
    next_naive = start_naive + timedelta(hours=len(prices))
    next_dt = next_naive.replace(tzinfo=FIN_TZ)
    now_fin = datetime.now(FIN_TZ)
    target_end_dt = (now_fin + timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)

    q15_all = {}
    if csv_q15_map:
        q15_all.update(csv_q15_map)
    if old_15m_data and old_15m_data.get("prices"):
        s15 = datetime.fromisoformat(old_15m_data["start"]).replace(tzinfo=None)
        for idx, v in enumerate(old_15m_data["prices"]):
            q15_all[s15 + timedelta(minutes=15 * idx)] = clean_price(v, 2)

    lookback_days = 365 if backfill_15m else 7
    fetch_from = min(next_dt, now_fin - timedelta(days=lookback_days))
    print(f"Haetaan 15 min spot-hinnat: {fetch_from.isoformat()} -> {target_end_dt.isoformat()}")

    fetched_q15 = fetch_sahkotin_range(fetch_from, target_end_dt)
    porssisahko_q15 = fetch_porssisahko_v2()
    # Yhdistetään molemmat lähteet deduplikoituna (Pörssisähkö.net v2 täydentää uusimmat julkaistut vartit)
    fetched_q15.update(porssisahko_q15)
    q15_all.update(fetched_q15)

    hourly_derived = derive_hourly_from_q15(fetched_q15)

    if hourly_derived:
        # 1. Korjaa mahdolliset puuttuneet/muuttuneet tunnit hakuikkunassa (esim. viimeiset 7 vrk)
        for hr_naive, avg_val in hourly_derived.items():
            delta_sec = (hr_naive - start_naive).total_seconds()
            if delta_sec >= 0 and delta_sec % 3600 == 0:
                idx = int(delta_sec // 3600)
                if idx < len(prices):
                    prices[idx] = avg_val

        # 2. Lisää uudet tunnit loppuun asti
        max_fetched_naive = max(hourly_derived.keys())
        cur_naive = start_naive + timedelta(hours=len(prices))
        while cur_naive <= max_fetched_naive:
            avg_val = hourly_derived.get(cur_naive)
            if avg_val is None:
                avg_val = prices[-1] if prices else 8.0
            prices.append(avg_val)
            cur_naive += timedelta(hours=1)

    old_hourly_prices = old_spot_data.get("prices", []) if old_spot_data else []
    hourly_changed = (
        not old_spot_data
        or spot_data["start"] != old_spot_data.get("start")
        or prices != old_hourly_prices
    )

    if hourly_changed:
        spot_data["prices"] = prices
        spot_data["updated"] = now_fin.strftime("%Y-%m-%d %H:%M")
        with open(SPOT_FILE, "w", encoding="utf-8") as f:
            json.dump(spot_data, f, separators=(",", ":"))
        print(f"Tallennettu {SPOT_FILE} ({len(prices)} tuntia).")
    else:
        print(f"{SPOT_FILE}: ei uusia hintamuutoksia ({len(prices)} tuntia).")

    if q15_all:
        max_15_dt = max(q15_all.keys())
        min_15_dt = max(min(q15_all.keys()), max_15_dt - timedelta(days=365)).replace(
            minute=0, second=0, microsecond=0
        )
        q15_list = []
        cur_15 = min_15_dt
        last_v = q15_all.get(min_15_dt, 8.0)
        while cur_15 <= max_15_dt:
            v = q15_all.get(cur_15)
            if v is None:
                v = q15_all.get(cur_15.replace(minute=0), last_v)
            last_v = clean_price(v, 2)
            q15_list.append(last_v)
            cur_15 += timedelta(minutes=15)

        new_start_15 = min_15_dt.strftime("%Y-%m-%dT%H:%M:%S")
        old_15_prices = old_15m_data.get("prices", []) if old_15m_data else []
        q15_changed = (
            not old_15m_data
            or new_start_15 != old_15m_data.get("start")
            or q15_list != old_15_prices
        )

        if q15_changed:
            q15_obj = {
                "start": new_start_15,
                "resolution": "15m",
                "updated": now_fin.strftime("%Y-%m-%d %H:%M"),
                "prices": q15_list,
            }
            with open(SPOT_15M_FILE, "w", encoding="utf-8") as f:
                json.dump(q15_obj, f, separators=(",", ":"))
            print(f"Tallennettu {SPOT_15M_FILE} ({len(q15_list)} varttia alkaen {new_start_15}).")
        else:
            print(f"{SPOT_15M_FILE}: ei uusia hintamuutoksia ({len(q15_list)} varttia).")


def fetch_neste_oil_price(postal_code="21260", product_number="160360", volume_l=1000):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.neste.fi/yksityisille/tuotteet/lammitysoljyt/lammitysoljytilaus",
    }
    for qty in (volume_l, 0):
        url = (
            f"https://www.neste.fi/api/proxy/get-prices"
            f"?postalCode={postal_code}&productNumbers={product_number}&quantities={qty}&installments=1"
        )
        try:
            data = fetch_json(url, headers=headers)
            item = data.get(str(product_number), {})
            price = item.get("unitPriceTaxed")
            if price is not None and float(price) > 0:
                val = clean_price(price, 4)
                print(
                    f"Neste API palautti litrahinnan: {val} €/l "
                    f"(postinumero {postal_code}, määrä {qty} l)"
                )
                return val, qty
        except Exception as e:
            print(f"Neste API -haku (quantities={qty}) epäonnistui: {e}")
    return None, None


def recompute_yearly_averages(monthly_dict):
    averages = {}
    for year_str in sorted(monthly_dict.keys()):
        valid = [float(v) for v in monthly_dict[year_str] if v is not None and float(v) > 0]
        if valid:
            averages[year_str] = clean_price(sum(valid) / len(valid), 2)
    return averages


def update_oil_prices():
    old_oil_data = None
    if os.path.exists(OIL_FILE):
        with open(OIL_FILE, "r", encoding="utf-8") as f:
            old_oil_data = json.load(f)

    oil_data = json.loads(json.dumps(old_oil_data)) if old_oil_data else {
        "updated": "",
        "source": "Tilastokeskus (Kuluttajahintaindeksi, Kevyt polttoöljy 1 l, taulukko 11xx) + Neste 21260 päivähinta",
        "unit": "EUR/l (sis. ALV)",
        "current_price": 1.87,
        "yearly_averages": {},
        "monthly": {},
        "daily_neste": {},
    }

    # 1. Tilastokeskuksen kuukausihinnat (PxWeb API, uusi 11xx.px-rakenne)
    px_url = "https://pxdata.stat.fi/PxWeb/api/v1/fi/StatFin/khi/11xx.px"
    try:
        meta = fetch_json(px_url)
        variables = meta.get("variables", [])
        query_items = []
        months_from_2021 = []

        for var in variables:
            code = var["code"]
            text = var.get("text", "")
            code_or_text = f"{code} {text}".lower()
            vals = var.get("values", [])
            texts = var.get("valueTexts", [])

            if var.get("time") or any(k in code_or_text for k in ["kuukausi", "timeperiod"]):
                months_from_2021 = [m for m in vals if m >= "2021M01"]
                query_items.append({
                    "code": code,
                    "selection": {"filter": "item", "values": months_from_2021},
                })
            elif any("polttoöljy" in t.lower() for t in texts) or any(
                k in code_or_text for k in ["hyödyke", "tuote", "commodity", "coicop"]
            ):
                oil_code = next(
                    (v for v, t in zip(vals, texts) if "polttoöljy" in t.lower()),
                    vals[0],
                )
                query_items.append({
                    "code": code,
                    "selection": {"filter": "item", "values": [oil_code]},
                })
            else:
                query_items.append({
                    "code": code,
                    "selection": {"filter": "item", "values": [vals[0]]},
                })

        query_payload = {
            "query": query_items,
            "response": {"format": "json-stat2"},
        }

        res = fetch_json(px_url, data=json.dumps(query_payload).encode("utf-8"))
        values = res.get("value", [])

        monthly_dict = {}
        updated_months = 0
        for m_code, val in zip(months_from_2021, values):
            if val is not None and float(val) > 0:
                year_str, month_str = m_code.split("M")
                m_idx = int(month_str) - 1
                if year_str not in monthly_dict:
                    monthly_dict[year_str] = [None] * 12
                monthly_dict[year_str][m_idx] = clean_price(val, 2)
                updated_months += 1

        if monthly_dict:
            oil_data["monthly"] = monthly_dict
            print(f"Tilastokeskuksen kuukausihinnat päivitetty ({updated_months} kuukautta).")
    except Exception as e:
        print(f"Tilastokeskuksen päivitys ohitettiin ({e}).")

    oil_data["yearly_averages"] = recompute_yearly_averages(oil_data.get("monthly", {}))

    # 2. Nesteen suora API-haku (21260 / kesälaatu / 1000 l)
    neste_price, used_qty = fetch_neste_oil_price(postal_code="21260", product_number="160360", volume_l=1000)
    today_str = datetime.now(FIN_TZ).strftime("%Y-%m-%d")
    daily_neste = dict(sorted(oil_data.get("daily_neste", {}).items()))

    if neste_price:
        daily_neste[today_str] = neste_price
        oil_data["current_price"] = clean_price(neste_price, 4)
        print(f"Päivitetty Nesteen hinta {today_str}: {neste_price} €/l")
    else:
        print("Huom: Nesteen hintaa ei saatu haettua tänään.")

    oil_data["daily_neste"] = daily_neste
    oil_data["source"] = (
        "Tilastokeskus (Kuluttajahintaindeksi, Kevyt polttoöljy 1 l, taulukko 11xx) + Neste 21260 päivähinta"
    )
    oil_data["neste_config"] = {
        "postal_code": "21260",
        "volume_l": used_qty if used_qty is not None else oil_data.get("neste_config", {}).get("volume_l", 1000),
        "grade": "kesälaatu (160360)",
    }

    def strip_updated(d):
        if not d:
            return None
        return {k: v for k, v in d.items() if k != "updated"}

    if strip_updated(oil_data) != strip_updated(old_oil_data):
        oil_data["updated"] = today_str
        with open(OIL_FILE, "w", encoding="utf-8") as f:
            json.dump(oil_data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("Polttoöljyn hintatiedot tallennettu.")
    else:
        print(f"{OIL_FILE}: ei uusia hintamuutoksia.")


def validate_outputs():
    """Tarkistaa JSON-tiedostojen eheyden ennen git-committia."""
    # 1. spot_tuntihinnat.json
    with open(SPOT_FILE, "r", encoding="utf-8") as f:
        sh = json.load(f)
    sh_prices = sh.get("prices", [])
    if len(sh_prices) < 40000:
        raise ValueError(f"{SPOT_FILE}: odottamattoman vähän tunteja ({len(sh_prices)})")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in sh_prices):
        raise ValueError(f"{SPOT_FILE}: sisältää epäkelpoja hinta-arvoja")
    datetime.fromisoformat(sh["start"])

    # 2. spot_15min.json
    with open(SPOT_15M_FILE, "r", encoding="utf-8") as f:
        s15 = json.load(f)
    s15_prices = s15.get("prices", [])
    if len(s15_prices) < 1000:
        raise ValueError(f"{SPOT_15M_FILE}: odottamattoman vähän vartteja ({len(s15_prices)})")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in s15_prices):
        raise ValueError(f"{SPOT_15M_FILE}: sisältää epäkelpoja hinta-arvoja")
    datetime.fromisoformat(s15["start"])

    # 3. oljy_hinnat.json
    with open(OIL_FILE, "r", encoding="utf-8") as f:
        oil = json.load(f)
    cur_price = oil.get("current_price")
    if not isinstance(cur_price, (int, float)) or not math.isfinite(cur_price) or not (0.5 <= cur_price <= 5.0):
        raise ValueError(f"{OIL_FILE}: epäkelpo current_price ({cur_price})")
    if not oil.get("monthly"):
        raise ValueError(f"{OIL_FILE}: monthly puuttuu")

    print(
        f"Validointi OK: {len(sh_prices)} tuntia, {len(s15_prices)} varttia, "
        f"öljy {cur_price} €/l ({len(oil.get('daily_neste', {}))} Neste-päivää)."
    )


def main():
    parser = argparse.ArgumentParser(description="Päivitä spot-sähkön ja polttoöljyn hinnat.")
    parser.add_argument(
        "--backfill-15m",
        action="store_true",
        help="Hakee viimeisen 365 vrk todelliset 15 min hinnat Sähkötin API:sta.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Tarkistaa vain olemassa olevien JSON-tiedostojen eheyden ilman verkkohakua.",
    )
    args = parser.parse_args()

    if args.validate_only:
        validate_outputs()
        return

    update_spot_prices(backfill_15m=args.backfill_15m)
    update_oil_prices()
    validate_outputs()


if __name__ == "__main__":
    main()
