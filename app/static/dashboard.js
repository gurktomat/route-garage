(() => {
  "use strict";

  const KM_TO_MI = 0.621371;
  const BAR_TO_PSI = 14.5037738;
  const R2_DEFAULT_PACK_KWH = 94;
  const FLAT_SUPPLY_BENCHMARK_CENTS = 8.5;
  const RING_CIRCUMFERENCE = 2 * Math.PI * 49; // r=49 -> 307.88
  const DONUT_CIRCUMFERENCE = 2 * Math.PI * 50; // r=50 -> 314.16

  const savedUnits = localStorage.getItem("rg_units");
  const savedRateMode = localStorage.getItem("rg_rate_mode");

  const state = {
    units: savedUnits === "metric" ? "metric" : "imperial",
    rateMode: savedRateMode === "allin" ? "allin" : "supply",
    chartTab: "24h", // '24h' | 'da' | '5m'
    chargePlan: "limit", // 'limit' | 'soc80' | 'kwh25' | 'kwh50'
    sessionsView: "sessions", // 'sessions' | 'monthly'
    sessionFilter: "charged", // 'charged' | 'home' | 'all'
    breakdownMode: "rates", // 'rates' | 'subsystems'
    breakdownScope: "all", // 'all' | 'session'
    drawerTab: "pricing", // 'pricing' | 'watchdog'
    showCoords: false,
    demoMode: false,
    expandedSessionIdx: 0,
    hoveredPart: null,
    sseConnected: false,

    health: null,
    comed: null,
    car: null,
    charging: null,
    alerts: null,

    // Canvas chart hitboxes & animation progress
    chartAnim: 1,
    chartRaf: null,
    chartPoints: [],
    hoveredChartIdx: -1,

    // Number tween cache
    numCache: {},
  };

  // --- DOM & Formatting Helpers ---------------------------------------------
  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $("ui-toast");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => {
      el.hidden = true;
    }, 3400);
  }

  function tweenNumber(key, target, decimals, formatter) {
    const el = $(key);
    if (!el || target === null || target === undefined || Number.isNaN(Number(target))) {
      if (el && (target === null || target === undefined)) el.textContent = "--";
      return;
    }
    const endVal = Number(target);
    const prev = state.numCache[key];
    state.numCache[key] = endVal;

    if (prev === undefined || Math.abs(endVal - prev) < 0.001) {
      el.textContent = formatter ? formatter(endVal) : endVal.toFixed(decimals);
      return;
    }

    const startTime = performance.now();
    const duration = 500;
    function step(now) {
      const t = Math.min(1, (now - startTime) / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      const cur = prev + (endVal - prev) * eased;
      el.textContent = formatter ? formatter(cur) : cur.toFixed(decimals);
      if (t < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  function formatUsd(val) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "--";
    const n = Number(val);
    return n < 0 ? `-$${Math.abs(n).toFixed(2)}` : `$${n.toFixed(2)}`;
  }

  function formatDist(km, mi) {
    if (state.units === "metric") {
      if (km == null && mi == null) return null;
      const k = km != null ? km : mi / KM_TO_MI;
      return `${Math.round(k)} km`;
    }
    if (mi == null && km == null) return null;
    const m = mi != null ? mi : km * KM_TO_MI;
    return `${Math.round(m)} mi`;
  }

  function formatTempC(tempC) {
    if (tempC == null) return "--°";
    if (state.units === "metric") return `${Math.round(tempC)}°C`;
    return `${Math.round((tempC * 9) / 5 + 32)}°F`;
  }

  function formatDuration(mins) {
    if (mins == null || Number.isNaN(Number(mins)) || mins <= 0) return null;
    const total = Math.round(Number(mins));
    if (total < 60) return `${total}m`;
    const h = Math.floor(total / 60);
    const m = total % 60;
    return m > 0 ? `${h}h ${m}m` : `${h}h`;
  }

  function titleWords(str) {
    return String(str || "")
      .replace(/_/g, " ")
      .replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function parseLocalParts(localStr) {
    if (!localStr || typeof localStr !== "string") return null;
    const m = localStr.match(/^(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})(?:\s+([A-Z]+))?/);
    if (!m) return null;
    const year = Number(m[1]);
    const month = Number(m[2]) - 1;
    const day = Number(m[3]);
    const hour24 = Number(m[4]);
    const minute = m[5];
    const tz = m[6] || "";
    const dt = new Date(year, month, day, hour24, Number(minute));
    const weekday = dt.toLocaleDateString("en-US", { weekday: "short" });
    const monthShort = dt.toLocaleDateString("en-US", { month: "short" });
    const ampm = hour24 >= 12 ? "PM" : "AM";
    const hour12 = hour24 % 12 || 12;
    return {
      weekday,
      monthShort,
      day,
      hour24,
      hour12,
      minute,
      ampm,
      tz,
      time12: `${hour12}:${minute} ${ampm}`,
      axisShort: `${hour12}${ampm.toLowerCase()[0]}`,
      fullFriendly: `${weekday}, ${monthShort} ${day} · ${hour12}:${minute} ${ampm}`,
      hourBucketFriendly: `${weekday} ${hour12}:${minute} ${ampm}`,
    };
  }

  function formatSessionDate(localStr, isoStr) {
    const p = parseLocalParts(localStr);
    if (p) return p.fullFriendly;
    if (isoStr) {
      const d = new Date(isoStr);
      if (!Number.isNaN(d.getTime())) {
        return d.toLocaleString("en-US", {
          weekday: "short",
          month: "short",
          day: "numeric",
          hour: "numeric",
          minute: "2-digit",
        });
      }
    }
    return localStr || "Charging Session";
  }

  function formatHourLabel(localStr, includeWeekday = false) {
    const p = parseLocalParts(localStr);
    if (!p) return localStr || "--";
    return includeWeekday ? p.hourBucketFriendly : p.time12;
  }

  function formatHHMM(hhmm) {
    if (!hhmm || !hhmm.includes(":")) return hhmm || "";
    const [hStr, mStr] = hhmm.split(":");
    const h = Number(hStr);
    if (Number.isNaN(h)) return hhmm;
    const ampm = h >= 12 ? "PM" : "AM";
    const h12 = h % 12 || 12;
    return mStr === "00" ? `${h12}${ampm[0].toLowerCase()}m` : `${h12}:${mStr} ${ampm}`;
  }

  function formatGear(gear) {
    const g = String(gear || "park").toLowerCase();
    if (g === "park") return "P";
    if (g === "drive") return "D";
    if (g === "reverse") return "R";
    if (g === "neutral") return "N";
    return g.toUpperCase().slice(0, 4);
  }

  function rateColor(cents) {
    if (cents < 0) return "#38bdf8";
    if (cents <= 3.0) return "#34d399";
    if (cents <= 8.0) return "#f5b700";
    return "#fb7185";
  }

  // --- Realistic Preview Telemetry Built Using REAL Live ComEd Rates --------
  function buildPreviewData(comedData) {
    const hourly = (comedData && comedData.hourly_24h) || [];
    const adder = Number(comedData?.config?.delivery_adder_cents_kwh || 0);
    const curSupply = Number(comedData?.current?.hour_avg_supply_cents_kwh ?? 2.8);

    const nightSlice = hourly.slice(
      Math.min(12, Math.max(0, hourly.length - 16)),
      Math.min(15, hourly.length)
    );
    const chosenHours = (
      nightSlice.length >= 3 ? nightSlice.slice(0, 3) : hourly.slice(0, 3)
    )
      .slice()
      .reverse();

    const kwhSplits = [10.4, 11.2, 5.2];
    let supplyCentsSum = 0;
    const receiptHours = chosenHours.map((h, i) => {
      const kwh = kwhSplits[i] || 6.0;
      const sc = Number(h.supply_cents_kwh);
      supplyCentsSum += kwh * sc;
      return {
        hour_utc: h.hour_utc,
        hour_local: h.hour_local,
        kwh,
        supply_cents_kwh: sc,
        all_in_cents_kwh: Number((sc + adder).toFixed(2)),
        supply_cost_usd: Number(((kwh * sc) / 100).toFixed(3)),
        total_cost_usd: Number(((kwh * (sc + adder)) / 100).toFixed(3)),
      };
    });

    const s1Kwh = 26.8;
    const s1SupplyUsd = Number((supplyCentsSum / 100).toFixed(2));
    const s1TotalUsd = Number(((supplyCentsSum + s1Kwh * adder) / 100).toFixed(2));
    const s1AvgSupply = receiptHours.length
      ? Number((supplyCentsSum / s1Kwh).toFixed(2))
      : curSupply;

    const car = {
      _preview: true,
      vehicle: { name: "Rivian R2 (Sample)", model: "R2", vin_last6: "DEMO" },
      battery: {
        soc_pct: 62,
        limit_pct: 80,
        range_km: 318,
        range_mi: 198,
        usable_capacity_kwh: 94.0,
        chemistry: "nmc",
        lv_12v_health: "normal",
      },
      tires: {
        front_left: { psi: 42.0, bar: 2.9, status: "ok" },
        front_right: { psi: 42.0, bar: 2.9, status: "ok" },
        rear_left: { psi: 42.1, bar: 2.9, status: "ok" },
        rear_right: { psi: 41.9, bar: 2.89, status: "ok" },
        any_warning: false,
      },
      software: {
        installed_version: "2026.42.0",
        available_version: null,
        status: "idle",
        update_available: false,
      },
      charging: {
        state: "charging_ready",
        plugged_in: false,
        time_to_end_of_charge: 0,
        schedule: { enabled: true, start_time: "23:00", end_time: "06:00", amps: 48 },
      },
      power_state: "sleep",
      gear: "park",
      drive_mode: "All-Purpose",
      odometer_mi: 1842.6,
      cabin_temp_c: 20.5,
      locks: {
        front_left: "locked",
        front_right: "locked",
        rear_left: "locked",
        rear_right: "locked",
        liftgate: "locked",
        frunk: "locked",
        all_locked: true,
      },
      windows: {
        front_left: "closed",
        front_right: "closed",
        rear_left: "closed",
        rear_right: "closed",
        all_closed: true,
      },
      location: { lat: 41.88, lon: -87.63 },
    };

    const sessions = [
      {
        start_local: receiptHours[0]?.hour_local || "Overnight Home Charge",
        end_local: receiptHours[receiptHours.length - 1]?.hour_local || "Morning",
        plugged_minutes: 510,
        active_charging_minutes: 146,
        energy_kwh: s1Kwh,
        range_added_km: 148,
        range_added_mi: 92,
        start_soc_pct: 58,
        end_soc_pct: 85,
        target_soc_pct: 85,
        max_power_kw: 11.4,
        breakdown: { pack_kwh: 25.1, thermal_kwh: 0.9, outlets_kwh: 0.0, system_kwh: 0.8 },
        cost: s1TotalUsd,
        currency: "USD",
        cost_source: "comed",
        source: "preview",
        charger_type: "WALLBOX",
        vendor: "Home",
        is_home_charger: true,
        comed: {
          supply_cost_usd: s1SupplyUsd,
          delivery_cost_usd: Number(((s1Kwh * adder) / 100).toFixed(2)),
          total_cost_usd: s1TotalUsd,
          avg_supply_cents_kwh: s1AvgSupply,
          avg_total_cents_kwh: Number((s1AvgSupply + adder).toFixed(2)),
          pricing_basis: "hourly_buckets",
          hourly: receiptHours,
        },
      },
    ];

    const charging = {
      _preview: true,
      live_recorder: {
        feed: "preview",
        plugged_in: false,
        charger_state: "charging_ready",
        power_kw: 0.0,
        time_to_end_min: null,
        active_session: null,
      },
      rivian_sync: { ok: false, preview: true },
      summary: {
        session_count: 1,
        comed_priced_sessions: 1,
        total_energy_kwh: s1Kwh,
        total_cost_usd: s1TotalUsd,
        comed_supply_cost_usd: s1SupplyUsd,
        comed_total_cost_usd: s1TotalUsd,
        comed_avg_cents_kwh: Number(((s1TotalUsd * 100) / s1Kwh).toFixed(2)),
      },
      monthly_ledger: {
        months: [
          {
            month_key: "2026-11",
            label: "Nov 2026 (Demo)",
            session_count: 1,
            energy_kwh: s1Kwh,
            supply_cost_usd: s1SupplyUsd,
            total_cost_usd: s1TotalUsd,
            avg_supply_cents_kwh: s1AvgSupply,
            avg_total_cents_kwh: Number((s1AvgSupply + adder).toFixed(2)),
            est_miles_added: 92,
            equiv_gas_usd: 14.0,
            gas_savings_supply_usd: Number((14.0 - s1SupplyUsd).toFixed(2)),
            gas_savings_total_usd: Number((14.0 - s1TotalUsd).toFixed(2)),
          },
        ],
        ev_vs_gas: {
          total_energy_kwh: s1Kwh,
          est_miles_added: 92,
          ev_supply_cost_usd: s1SupplyUsd,
          ev_total_cost_usd: s1TotalUsd,
          equiv_gas_usd: 14.0,
          gas_savings_supply_usd: Number((14.0 - s1SupplyUsd).toFixed(2)),
          gas_savings_total_usd: Number((14.0 - s1TotalUsd).toFixed(2)),
          gas_price_per_gal: 3.65,
          ice_mpg: 24.0,
        },
      },
      sessions,
    };

    return { car, charging };
  }

  // --- Data Fetching & Real-Time SSE Live Push ------------------------------
  async function fetchAll(forceComed = false) {
    const btnSync = $("btn-refresh");
    if (btnSync) btnSync.classList.add("spinning");

    try {
      const [healthRes, comedRes, alertsRes] = await Promise.all([
        fetch("/health"),
        fetch(forceComed ? "/comed?refresh=true" : "/comed"),
        fetch("/alerts"),
      ]);

      state.health = healthRes.ok ? await healthRes.json() : null;
      state.comed = comedRes.ok ? await comedRes.json() : null;
      state.alerts = alertsRes.ok ? await alertsRes.json() : null;

      const loggedIn = Boolean(state.health?.rivian_logged_in);

      if (loggedIn) {
        const [carRes, chgRes] = await Promise.all([fetch("/car"), fetch("/charging")]);
        state.car = carRes.ok ? await carRes.json() : null;
        state.charging = chgRes.ok ? await chgRes.json() : null;
      } else {
        const chgRes = await fetch("/charging");
        const realLocalCharging = chgRes.ok ? await chgRes.json() : null;
        if (state.demoMode) {
          const preview = buildPreviewData(state.comed);
          state.car = preview.car;
          state.charging =
            realLocalCharging && realLocalCharging.sessions?.length
              ? realLocalCharging
              : preview.charging;
        } else {
          state.car = null;
          state.charging = realLocalCharging;
        }
      }

      renderAll(true);
    } catch (err) {
      console.error("Dashboard sync failed:", err);
      showToast("Could not reach local Route Garage server");
    } finally {
      if (btnSync) setTimeout(() => btnSync.classList.remove("spinning"), 350);
    }
  }

  function applyLiveVehicleDelta(payload) {
    if (!payload) return;
    if (state.charging && payload.live_recorder) {
      state.charging.live_recorder = payload.live_recorder;
    }
    if (state.health && payload.alerts_feed) {
      state.health.alerts_feed = payload.alerts_feed;
    }

    const f = payload.fields || {};
    if (state.car && !state.car._preview) {
      state.car.cache_age_s = 0;
      if (f.batteryLevel != null) state.car.battery.soc_pct = f.batteryLevel;
      if (f.batteryLimit != null) state.car.battery.limit_pct = f.batteryLimit;
      if (f.powerState != null) state.car.power_state = f.powerState;
      if (f.gearStatus != null) state.car.gear = f.gearStatus;
      if (f.driveMode != null) state.car.drive_mode = f.driveMode;
      if (f.cabinClimateInteriorTemperature != null) {
        state.car.cabin_temp_c = f.cabinClimateInteriorTemperature;
      }
      if (f.chargerState != null) state.car.charging.state = f.chargerState;
      if (f.connectionState != null) {
        state.car.charging.plugged_in = f.connectionState === "connected";
      }

      const lockMap = {
        front_left: "doorFrontLeftLocked",
        front_right: "doorFrontRightLocked",
        rear_left: "doorRearLeftLocked",
        rear_right: "doorRearRightLocked",
        liftgate: "closureLiftgateLocked",
        frunk: "closureFrunkLocked",
      };
      let lockTouched = false;
      Object.entries(lockMap).forEach(([k, rk]) => {
        if (f[rk] != null && state.car.locks) {
          state.car.locks[k] = f[rk];
          lockTouched = true;
        }
      });
      if (lockTouched && state.car.locks) {
        const vals = Object.keys(lockMap)
          .map((k) => state.car.locks[k])
          .filter(Boolean);
        state.car.locks.all_locked = vals.length ? vals.every((v) => v === "locked") : null;
      }

      const winMap = {
        front_left: "windowFrontLeftClosed",
        front_right: "windowFrontRightClosed",
        rear_left: "windowRearLeftClosed",
        rear_right: "windowRearRightClosed",
      };
      let winTouched = false;
      Object.entries(winMap).forEach(([k, rk]) => {
        if (f[rk] != null && state.car.windows) {
          state.car.windows[k] = f[rk];
          winTouched = true;
        }
      });
      if (winTouched && state.car.windows) {
        const vals = Object.keys(winMap)
          .map((k) => state.car.windows[k])
          .filter(Boolean);
        state.car.windows.all_closed = vals.length ? vals.every((v) => v === "closed") : null;
      }

      const tireMap = {
        front_left: "FrontLeft",
        front_right: "FrontRight",
        rear_left: "RearLeft",
        rear_right: "RearRight",
      };
      Object.entries(tireMap).forEach(([k, suf]) => {
        if (f[`tirePressure${suf}`] != null && state.car.tires?.[k]) {
          const bar = Number(f[`tirePressure${suf}`]);
          state.car.tires[k].bar = Number(bar.toFixed(2));
          state.car.tires[k].psi = Number((bar * BAR_TO_PSI).toFixed(1));
        }
        if (f[`tirePressureStatus${suf}`] != null && state.car.tires?.[k]) {
          state.car.tires[k].status = String(f[`tirePressureStatus${suf}`]).toLowerCase();
        }
      });
    }

    renderTopAndVehicle();
    renderComedHero();
  }

  function connectSSE() {
    if (!window.EventSource) return;
    const es = new EventSource("/events");
    es.addEventListener("connected", () => {
      state.sseConnected = true;
      renderTopAndVehicle();
    });
    es.addEventListener("vehicle_delta", (ev) => {
      try {
        applyLiveVehicleDelta(JSON.parse(ev.data));
      } catch {
        // ignore malformed frame
      }
    });
    es.addEventListener("comed_tick", async () => {
      try {
        const r = await fetch("/comed");
        if (r.ok) {
          state.comed = await r.json();
          renderTopAndVehicle();
          renderComedHero();
          drawComedCanvas();
        }
      } catch {
        // ignore transient error
      }
    });
    es.addEventListener("alert", async (ev) => {
      try {
        const entry = JSON.parse(ev.data);
        if (entry?.title) showToast(`${entry.title} — ${entry.body || ""}`);
        const r = await fetch("/alerts");
        if (r.ok) {
          state.alerts = await r.json();
          renderAlerts();
        }
      } catch {
        // ignore
      }
    });
    es.onerror = () => {
      state.sseConnected = false;
    };
  }

  // --- Render Battery 20-Cell Matrix ----------------------------------------
  function ensureBatteryCells() {
    const wrap = $("battery-cells");
    if (!wrap || wrap.children.length === 20) return;
    wrap.innerHTML = "";
    for (let i = 0; i < 20; i++) {
      const cell = document.createElement("div");
      cell.className = "batt-cell";
      wrap.appendChild(cell);
    }
  }

  // --- Top Bar & Vehicle Stage Renderer -------------------------------------
  function renderTopAndVehicle() {
    ensureBatteryCells();

    $("btn-units").textContent = state.units === "imperial" ? "mi · °F" : "km · °C";
    $("mode-supply").classList.toggle("active", state.rateMode === "supply");
    $("mode-allin").classList.toggle("active", state.rateMode === "allin");

    const health = state.health || {};
    const comed = state.comed || {};
    const car = state.car;
    const chg = state.charging;
    const loggedIn = Boolean(health.rivian_logged_in);

    // Connect banner & Demo toggle visibility
    const banner = $("connect-banner");
    const btnDemo = $("btn-demo-toggle");
    const btnOpenLogin = $("btn-open-login");
    const previewChip = $("veh-preview-chip");
    if (banner) banner.hidden = loggedIn;
    if (btnOpenLogin) btnOpenLogin.hidden = loggedIn;
    if (btnDemo) {
      btnDemo.hidden = loggedIn;
      btnDemo.classList.toggle("off", !state.demoMode);
      $("demo-toggle-text").textContent = state.demoMode ? "Demo: ON" : "Demo: OFF";
    }
    if (previewChip) previewChip.hidden = loggedIn || !state.demoMode;

    // Topbar status pills
    const dotRiv = $("dot-rivian");
    const lblRiv = $("label-rivian");
    if (loggedIn) {
      const feedHealthy = health.alerts_feed === "connected";
      dotRiv.className = feedHealthy ? "pulse-dot ok" : "pulse-dot warn";
      lblRiv.textContent = health.vehicle ? `${health.vehicle} · Connected` : "Rivian Connected";
    } else if (state.demoMode) {
      dotRiv.className = "pulse-dot warn";
      lblRiv.textContent = "Demo Mode · Sign In";
    } else {
      dotRiv.className = "pulse-dot err";
      lblRiv.textContent = "Rivian: Disconnected";
    }

    const adder = Number(comed.config?.delivery_adder_cents_kwh || 0);
    const curRate =
      state.rateMode === "allin"
        ? comed.current?.effective_cents_kwh
        : comed.current?.hour_avg_supply_cents_kwh;
    const dotComed = $("dot-comed");
    if (curRate != null) {
      dotComed.className = curRate < 0 ? "pulse-dot cyan" : "pulse-dot ok";
      $("label-comed").textContent = `ComEd ${curRate.toFixed(1)}¢`;
      $("svg-comed-rate").textContent = `${curRate.toFixed(1)}¢`;
      $("svg-comed-sub").textContent =
        state.rateMode === "allin" && adder > 0 ? "all-in / kWh" : "supply / kWh";
    }

    const liveRec = chg?.live_recorder || {};
    const cState = liveRec.charger_state || car?.charging?.state || null;
    const plugged =
      liveRec.plugged_in != null ? liveRec.plugged_in : Boolean(car?.charging?.plugged_in);
    const isActivelyCharging =
      cState === "charging_active" || cState === "smart_charging_active";

    const wb = car?.wallbox;
    const wbMaxLabel = wb?.max_amps
      ? `${Math.round(Number(wb.max_amps))}A WALLBOX`
      : "WALLBOX";

    const stageWrap = $("r2-stage-wrap");
    const plugIcon = $("icon-plug");
    const wallboxStatus = $("svg-wallbox-status");
    if (isActivelyCharging) {
      const pwr = Number(liveRec.power_kw || wb?.power_kw || 0).toFixed(1);
      stageWrap.dataset.charging = "active";
      if (plugIcon) plugIcon.textContent = "⚡";
      $("label-plug").textContent = `Charging · ${pwr} kW`;
      if (wallboxStatus) wallboxStatus.textContent = `CHARGING · ${pwr} KW`;
    } else if (plugged) {
      stageWrap.dataset.charging = "plugged";
      if (plugIcon) plugIcon.textContent = "🔌";
      $("label-plug").textContent = "Plugged · Standby";
      if (wallboxStatus) wallboxStatus.textContent = `${wbMaxLabel} · PLUGGED`;
    } else {
      stageWrap.dataset.charging = "false";
      if (plugIcon) plugIcon.textContent = "○";
      $("label-plug").textContent = loggedIn
        ? "Unplugged"
        : state.demoMode
        ? "Demo · Unplugged"
        : "Not Connected";
      if (wallboxStatus) wallboxStatus.textContent = `${wbMaxLabel} · UNPLUGGED`;
    }

    // Dynamic ambient aura color based on grid price
    const rootStyle = document.documentElement.style;
    if (curRate != null && curRate < 0) {
      rootStyle.setProperty("--aura-color", "#38bdf8");
      rootStyle.setProperty("--flow-mid", "#38bdf8");
    } else if (curRate != null && curRate > 8) {
      rootStyle.setProperty("--aura-color", "#f5b700");
      rootStyle.setProperty("--flow-mid", "#f5b700");
    } else {
      rootStyle.setProperty("--aura-color", "#34d399");
      rootStyle.setProperty("--flow-mid", "#34d399");
    }

    const freshnessEl = $("veh-freshness");
    const osTag = $("veh-os-tag");
    const schedTag = $("veh-sched-tag");

    if (!car) {
      if (freshnessEl) freshnessEl.hidden = true;
      if (osTag) osTag.hidden = true;
      if (schedTag) schedTag.hidden = true;
      $("veh-name").textContent = "Rivian Not Connected";
      $("veh-vin").textContent = "Offline";
      $("veh-power").textContent = "--";
      $("veh-gear").textContent = "--";
      $("veh-mode").textContent = "--";
      $("veh-cabin").textContent = "--°";
      $("veh-odo").textContent = "--";
      $("soc-pct").textContent = "--";
      $("soc-range").textContent = "---";
      $("soc-limit-pct").textContent = "--%";
      $("soc-delta-tag").hidden = true;
      const ring = $("soc-ring-arc");
      ring.setAttribute("stroke-dashoffset", String(RING_CIRCUMFERENCE));
      ring.style.strokeDashoffset = `${RING_CIRCUMFERENCE.toFixed(2)}px`;
      $("live-charger-state").textContent = "Not connected";
      $("live-power-kw").textContent = "0.0 kW";
      $("live-eta").textContent = "--";
      $("live-comed-cost").textContent = "$0.00";
      $("closure-text").textContent =
        "Connect your Rivian account above to stream live R2 battery, closures & charging";
      $("veh-location").textContent = "📍 Awaiting Login";
      ["tval-fr", "tval-rr", "tval-fl", "tval-rl"].forEach((id) => {
        if ($(id)) $(id).textContent = "-- psi";
      });
      Array.from($("battery-cells").children).forEach((c) => (c.className = "batt-cell"));
      return;
    }

    // Freshness + SSE badge
    if (freshnessEl) {
      if (car._preview) {
        freshnessEl.hidden = true;
      } else {
        freshnessEl.hidden = false;
        const age = Number(car.cache_age_s || 0);
        const ssePrefix = state.sseConnected ? "Live Push" : "Live";
        freshnessEl.textContent =
          age <= 3 ? `${ssePrefix} · now` : `${ssePrefix} · ${age}s`;
      }
    }

    // Software / OTA Version Pill
    const sw = car.software || {};
    if (osTag && (sw.installed_version || sw.available_version)) {
      osTag.hidden = false;
      if (sw.update_available && sw.available_version) {
        osTag.className = "mono os-tag update";
        const pct = sw.install_progress || sw.download_progress;
        osTag.textContent = pct
          ? `OTA ${sw.available_version} (${pct}%)`
          : `OTA Ready · ${sw.available_version}`;
      } else {
        osTag.className = "mono os-tag";
        osTag.textContent = `OS ${sw.installed_version}`;
      }
    } else if (osTag) {
      osTag.hidden = true;
    }

    $("veh-name").textContent = car.vehicle?.name || "Rivian R2";
    $("veh-vin").textContent = `${car.vehicle?.model || "R2"} · •••${(car.vehicle?.vin_last6 || "------").slice(-3)}`;
    $("veh-vin").title = car.vehicle?.vin_last6 ? `VIN ending in ${car.vehicle.vin_last6}` : "";
    $("veh-power").textContent = titleWords(car.power_state || "sleep");
    $("veh-gear").textContent = formatGear(car.gear);
    $("veh-mode").textContent = car.drive_mode ? titleWords(car.drive_mode) : "Standby";
    $("veh-cabin").textContent = formatTempC(car.cabin_temp_c);
    $("veh-odo").textContent =
      car.odometer_mi != null
        ? state.units === "metric"
          ? `${Math.round(car.odometer_mi / KM_TO_MI).toLocaleString()} km`
          : `${Math.round(car.odometer_mi).toLocaleString()} mi`
        : "--";

    // Pack header with chemistry / capacity & schedule window
    const packParts = ["HIGH-VOLTAGE PACK"];
    if (car.battery?.usable_capacity_kwh) {
      packParts.push(`${Math.round(car.battery.usable_capacity_kwh)} KWH`);
    }
    if (car.battery?.chemistry) {
      packParts.push(String(car.battery.chemistry).toUpperCase());
    }
    if (car.battery?.lv_12v_health === "low") {
      packParts.push("⚠ 12V LOW");
    }
    $("pack-title-label").textContent = packParts.join(" · ");

    const sched = car.charging?.schedule;
    if (schedTag && sched?.enabled && sched.start_time) {
      schedTag.hidden = false;
      schedTag.textContent = `Sched ${formatHHMM(sched.start_time)}–${formatHHMM(sched.end_time || "")}`;
    } else if (schedTag) {
      schedTag.hidden = true;
    }

    // SOC Ring & 20-cell matrix
    const soc = car.battery?.soc_pct;
    const limit = car.battery?.limit_pct;
    if (soc != null) {
      tweenNumber("soc-pct", soc, 0, (v) => String(Math.round(v)));
      const offset = RING_CIRCUMFERENCE * (1 - Math.max(0, Math.min(100, soc)) / 100);
      const ring = $("soc-ring-arc");
      ring.setAttribute("stroke-dashoffset", offset.toFixed(2));
      ring.style.strokeDashoffset = `${offset.toFixed(2)}px`;
      ring.style.stroke = soc < 20 ? "#fb7185" : "#34d399";
    }
    $("soc-range").textContent =
      formatDist(car.battery?.range_km, car.battery?.range_mi) || "--";
    $("soc-limit-pct").textContent = limit != null ? `${limit}%` : "--%";
    if (limit != null) {
      const deg = (Math.max(0, Math.min(100, limit)) / 100) * 360;
      $("soc-limit-dot").setAttribute("transform", `rotate(${deg.toFixed(1)} 60 60)`);
    }

    const deltaTag = $("soc-delta-tag");
    if (deltaTag && soc != null && limit != null) {
      deltaTag.hidden = false;
      const gap = Math.round(limit - soc);
      deltaTag.textContent = gap > 0 ? `+${gap}% to limit` : "At target";
    } else if (deltaTag) {
      deltaTag.hidden = true;
    }

    const filledCount = soc != null ? Math.round((soc / 100) * 20) : 0;
    const limitCellIdx =
      limit != null ? Math.min(19, Math.max(0, Math.round((limit / 100) * 20) - 1)) : -1;
    Array.from($("battery-cells").children).forEach((cell, idx) => {
      const classes = ["batt-cell"];
      if (idx < filledCount) {
        classes.push("filled");
        if (soc < 20) classes.push("low");
      } else if (isActivelyCharging && limitCellIdx >= idx) {
        classes.push("charging-wave");
        cell.style.animationDelay = `${(idx - filledCount) * 0.12}s`;
      }
      if (idx === limitCellIdx) classes.push("limit-marker");
      cell.className = classes.join(" ");
    });

    // Live charging console readouts
    if (isActivelyCharging) {
      $("live-charger-state").textContent =
        cState === "smart_charging_active" ? "Smart Charging" : "Charging";
    } else if (plugged) {
      const clean = cState
        ? cState.replace(/^charging_/, "").replace(/_/g, " ")
        : "Plugged · Ready";
      $("live-charger-state").textContent =
        clean.charAt(0).toUpperCase() + clean.slice(1);
    } else {
      $("live-charger-state").textContent = "Unplugged";
    }

    const pKw = isActivelyCharging ? liveRec.power_kw ?? 11.2 : 0.0;
    $("live-power-kw").textContent = `${Number(pKw).toFixed(1)} kW`;

    const etaMin = liveRec.time_to_end_min ?? car.charging?.time_to_end_of_charge;
    if (etaMin != null && etaMin > 0 && isActivelyCharging) {
      $("live-eta").textContent = formatDuration(etaMin) || "--";
    } else {
      $("live-eta").textContent = plugged ? "Target / Sched" : "--";
    }

    const activeSess = liveRec.active_session;
    const activeComedUsd =
      state.rateMode === "allin"
        ? activeSess?.comed?.total_cost_usd
        : activeSess?.comed?.supply_cost_usd;
    $("live-comed-cost").textContent =
      activeComedUsd != null
        ? `${formatUsd(activeComedUsd)} (${Number(activeSess.energy_kwh || 0).toFixed(1)} kWh)`
        : "$0.00";

    // TPMS 4-Corner Readouts on R2 Blueprint
    const tires = car.tires || {};
    const tireDefs = [
      { key: "front_right", rectId: "tire-fr", txtId: "tval-fr", label: "Front Right Tire" },
      { key: "rear_right", rectId: "tire-rr", txtId: "tval-rr", label: "Rear Right Tire" },
      { key: "front_left", rectId: "tire-fl", txtId: "tval-fl", label: "Front Left Tire" },
      { key: "rear_left", rectId: "tire-rl", txtId: "tval-rl", label: "Rear Left Tire" },
    ];
    const issues = [];

    tireDefs.forEach((td) => {
      const t = tires[td.key] || {};
      const rectEl = $(td.rectId);
      const txtEl = $(td.txtId);
      const isWarn = t.status && !["ok", "unknown", "valid"].includes(t.status);
      if (isWarn) issues.push(`${td.label} pressure (${t.status.replace(/_/g, " ")})`);

      let pillText = state.units === "metric" ? "TPMS OK" : "TPMS OK";
      if (state.units === "metric" && t.bar != null) {
        pillText = `${Number(t.bar).toFixed(2)} bar`;
      } else if (t.psi != null) {
        pillText = `${Math.round(Number(t.psi))} psi`;
      } else if (isWarn) {
        pillText = "LOW PSI";
      } else if (!t.status) {
        pillText = "Sleep";
      }

      if (txtEl) {
        txtEl.textContent = pillText;
        txtEl.setAttribute("fill", isWarn ? "#fb7185" : t.psi != null ? "#e2e8f0" : "#94a3b8");
      }
      if (rectEl) {
        rectEl.classList.toggle("zone-alert", Boolean(isWarn));
        const detail =
          t.psi != null
            ? `${t.psi.toFixed(1)} psi (${t.bar?.toFixed(2)} bar) · ${(t.status || "ok").toUpperCase()}`
            : `Status: ${(t.status || "sleeping / nominal").replace(/_/g, " ")}`;
        rectEl.dataset.status = `${td.label} — ${detail}`;
      }
    });

    // Closures & Locks zones on R2 SVG
    const locks = car.locks || {};
    const wins = car.windows || {};
    const zoneMap = [
      { id: "zone-frunk", lock: locks.frunk, win: null, label: "Frunk" },
      { id: "zone-liftgate", lock: locks.liftgate, win: null, label: "Liftgate" },
      { id: "zone-door-fl", lock: locks.front_left, win: wins.front_left, label: "Driver Door" },
      { id: "zone-door-fr", lock: locks.front_right, win: wins.front_right, label: "Front Right Door" },
      { id: "zone-door-rl", lock: locks.rear_left, win: wins.rear_left, label: "Rear Left Door" },
      { id: "zone-door-rr", lock: locks.rear_right, win: wins.rear_right, label: "Rear Right Door" },
    ];

    zoneMap.forEach((z) => {
      const el = $(z.id);
      const unlocked = z.lock && z.lock !== "locked";
      const winOpen = z.win && z.win !== "closed";
      if (unlocked) issues.push(`${z.label} unlocked`);
      if (winOpen) issues.push(`${z.label.replace(" Door", "")} window open`);
      if (el) {
        el.classList.toggle("zone-alert", Boolean(unlocked || winOpen));
        el.dataset.status = `${z.label}: ${z.lock || "locked"}${z.win ? ` · Window ${z.win}` : ""}`;
      }
    });

    if (!state.hoveredPart) {
      const shield = $("shield-dot");
      if (issues.length > 0) {
        shield.className = "shield-dot warn";
        $("closure-text").textContent = issues.join(" · ");
      } else {
        shield.className = "shield-dot ok";
        $("closure-text").textContent =
          locks.all_locked === false
            ? "Check vehicle locks"
            : "All 6 closures locked · 4 windows closed · TPMS nominal";
      }
    }

    // Privacy-first location toggle
    const loc = car.location || {};
    const locBtn = $("veh-location");
    if (loc.lat != null && loc.lon != null) {
      if (car._preview) {
        locBtn.textContent = "📍 Chicago · Demo Zone";
      } else if (state.showCoords) {
        locBtn.textContent = `📍 ${loc.lat.toFixed(4)}, ${loc.lon.toFixed(4)} · Hide`;
      } else {
        locBtn.textContent = "📍 Parked · GNSS Fix (Show)";
      }
    } else {
      locBtn.textContent = "📍 Parked";
    }
  }

  // --- ComEd Hero Gauge, Day-Ahead Intelligence & Charge Planner ------------
  function computePlanKwh() {
    const soc = state.car?.battery?.soc_pct;
    const limit = state.car?.battery?.limit_pct;
    const packKwh = Number(state.car?.battery?.usable_capacity_kwh || R2_DEFAULT_PACK_KWH);
    const limitBtn = $("plan-btn-limit");
    if (limitBtn) {
      limitBtn.textContent = limit != null ? `→ ${limit}%` : "To Limit";
    }

    if (state.chargePlan === "limit") {
      if (soc != null && limit != null && limit > soc + 0.5) {
        const kwh = ((limit - soc) / 100) * packKwh;
        return {
          kwh,
          title: `${Math.round(soc)}% → ${limit}% Limit (~${Math.max(1, Math.round(kwh))} kWh)`,
        };
      }
      return {
        kwh: 25,
        title:
          soc != null && limit != null && soc >= limit - 0.5
            ? `At ${limit}% Limit · +25 kWh Sample`
            : "+25 kWh Top-Up (~82 mi)",
      };
    }

    if (state.chargePlan === "soc80") {
      if (soc != null && 80 > soc + 0.5) {
        const kwh = ((80 - soc) / 100) * packKwh;
        return {
          kwh,
          title: `${Math.round(soc)}% → 80% (~${Math.max(1, Math.round(kwh))} kWh)`,
        };
      }
      return { kwh: 35, title: "+35 kWh Charge (~115 mi)" };
    }

    if (state.chargePlan === "kwh50") {
      return {
        kwh: 50,
        title: state.units === "metric" ? "+50 kWh (~265 km)" : "+50 kWh (~165 mi)",
      };
    }

    return {
      kwh: 25,
      title: state.units === "metric" ? "+25 kWh (~132 km)" : "+25 kWh (~82 mi)",
    };
  }

  function renderComedHero() {
    const comed = state.comed;
    if (!comed) return;

    const adder = Number(comed.config?.delivery_adder_cents_kwh || 0);
    const useAllIn = state.rateMode === "allin";
    const supplyRate = comed.current?.hour_avg_supply_cents_kwh;
    const displayRate =
      supplyRate != null ? (useAllIn ? supplyRate + adder : supplyRate) : null;
    const st = comed.stats_24h;
    const da = comed.day_ahead;

    if (displayRate != null) {
      tweenNumber("comed-hero-rate", displayRate, 1);

      const clamped = Math.max(-5, Math.min(20, displayRate));
      const angle = -90 + ((clamped - -5) / 25) * 180;
      $("rate-gauge-needle").setAttribute("transform", `rotate(${angle.toFixed(1)} 150 128)`);

      const badge = $("rate-tier-badge");
      if (displayRate < 0) {
        badge.className = "rate-tier-badge cyan";
        badge.textContent = "NEGATIVE · PAID TO CHARGE";
      } else if (displayRate <= 3.5) {
        badge.className = "rate-tier-badge";
        badge.textContent = "GREAT TIME TO CHARGE";
      } else if (displayRate <= 8.5) {
        badge.className = "rate-tier-badge gold";
        badge.textContent = "MODERATE DEMAND";
      } else {
        badge.className = "rate-tier-badge coral";
        badge.textContent = "HIGH PRICE · DELAY CHARGE";
      }

      const deltaPill = $("rate-delta-pill");
      if (deltaPill && st && supplyRate != null) {
        const diff = supplyRate - st.avg_supply_cents_kwh;
        deltaPill.hidden = false;
        if (diff <= -0.15) {
          deltaPill.className = "rate-delta-pill good mono";
          deltaPill.textContent = `▼ ${Math.abs(diff).toFixed(1)}¢ vs 24h avg`;
        } else if (diff >= 0.25) {
          deltaPill.className = "rate-delta-pill high mono";
          deltaPill.textContent = `▲ +${diff.toFixed(1)}¢ vs 24h avg`;
        } else {
          deltaPill.className = "rate-delta-pill mono";
          deltaPill.textContent = "≈ Near 24h avg";
        }
      }

      const plan = computePlanKwh();
      $("qcc-title").textContent = plan.title;
      document.querySelectorAll(".plan-pill").forEach((b) => {
        b.classList.toggle("active", b.dataset.plan === state.chargePlan);
      });

      const costNow = (plan.kwh * displayRate) / 100;
      tweenNumber("qcc-cost-25kwh", costNow, 2, formatUsd);
      $("qcc-cost-25kwh").style.color = rateColor(displayRate);

      // Prefer upcoming Day-Ahead optimal 4h window if available, else 24h cheapest hour
      const optWin = da?.optimal_window_4h;
      if (optWin) {
        const winRate = useAllIn ? optWin.avg_all_in_cents_kwh : optWin.avg_supply_cents_kwh;
        const winStart = formatHourLabel(optWin.start_local, false);
        const costOpt = (plan.kwh * winRate) / 100;
        $("qcc-best-lbl").textContent = `Best Ahead (${winStart} · ${winRate.toFixed(1)}¢)`;
        tweenNumber("qcc-cost-best", costOpt, 2, formatUsd);
      } else if (st?.cheapest_hour) {
        const bestRate = useAllIn
          ? st.cheapest_hour.all_in_cents_kwh
          : st.cheapest_hour.supply_cents_kwh;
        const bestTime = formatHourLabel(st.cheapest_hour.hour_local, false);
        const costBest = (plan.kwh * bestRate) / 100;
        $("qcc-best-lbl").textContent = `At Best (${bestTime} · ${bestRate.toFixed(1)}¢)`;
        tweenNumber("qcc-cost-best", costBest, 2, formatUsd);
      }
    }

    const inlineAdderBtn = $("btn-inline-adder");
    if (adder <= 0) {
      $("qcc-adder-note").textContent = useAllIn
        ? "All-In equals Supply (0¢ delivery adder)"
        : "ComEd hourly supply rate";
      if (inlineAdderBtn) inlineAdderBtn.hidden = false;
    } else {
      $("qcc-adder-note").textContent = useAllIn
        ? `Includes +${adder.toFixed(2)}¢/kWh delivery adder`
        : `Supply only (+${adder.toFixed(2)}¢ adder in All-In)`;
      if (inlineAdderBtn) inlineAdderBtn.hidden = true;
    }

    const l5 = comed.current?.latest_5min;
    if (l5) {
      const r5 = useAllIn ? l5.all_in_cents_kwh : l5.supply_cents_kwh;
      const t5 = formatHourLabel(l5.at_local, false);
      $("comed-latest-5m").textContent = `Latest 5-min tick: ${r5.toFixed(1)}¢/kWh at ${t5}`;
    }

    if (st) {
      const avg = useAllIn ? st.avg_supply_cents_kwh + adder : st.avg_supply_cents_kwh;
      $("stat-24h-avg").textContent = `${avg.toFixed(2)}¢/kWh`;

      if (st.min_5min_cents_kwh != null && st.max_5min_cents_kwh != null) {
        const lo = useAllIn ? st.min_5min_cents_kwh + adder : st.min_5min_cents_kwh;
        const hi = useAllIn ? st.max_5min_cents_kwh + adder : st.max_5min_cents_kwh;
        $("stat-5m-range").textContent = `5m: ${lo.toFixed(1)}¢ – ${hi.toFixed(1)}¢`;
      }

      if (st.cheapest_hour) {
        const chVal = useAllIn
          ? st.cheapest_hour.all_in_cents_kwh
          : st.cheapest_hour.supply_cents_kwh;
        $("stat-cheapest").textContent = `${chVal.toFixed(2)}¢`;
        $("stat-cheapest-time").textContent = formatHourLabel(
          st.cheapest_hour.hour_local,
          true
        );
      }
      if (st.priciest_hour) {
        const prVal = useAllIn
          ? st.priciest_hour.all_in_cents_kwh
          : st.priciest_hour.supply_cents_kwh;
        $("stat-priciest").textContent = `${prVal.toFixed(2)}¢`;
        $("stat-priciest-time").textContent = formatHourLabel(
          st.priciest_hour.hour_local,
          true
        );
      }
      $("stat-negative").textContent = String(st.negative_intervals_24h || 0);

      // Day-Ahead + Real-Time Smart Charge Advisor
      const curS = supplyRate ?? st.avg_supply_cents_kwh;
      const diff = curS - st.avg_supply_cents_kwh;
      const daPeak = da?.priciest_upcoming;
      const optWin = da?.optimal_window_4h;
      const adv = $("advisor-text");

      if (curS < 0) {
        adv.innerHTML = `<strong>ComEd supply is negative (${curS.toFixed(1)}¢/kWh)!</strong> Grid wind surplus is crediting power right now — plug in immediately.`;
      } else if (daPeak && daPeak.supply_cents_kwh >= 6.5 && curS <= 3.5) {
        const peakTime = formatHourLabel(daPeak.hour_local, false);
        adv.innerHTML = `Good window now (<strong>${curS.toFixed(1)}¢</strong>) — Day-Ahead forecasts a spike to <strong>${daPeak.supply_cents_kwh.toFixed(1)}¢</strong> around ${peakTime}. Charge before peak or late tonight.`;
      } else if (optWin && diff > 0.4) {
        const optStart = formatHourLabel(optWin.start_local, false);
        adv.innerHTML = `Current rate (${curS.toFixed(1)}¢) is above avg. Best upcoming 4h Day-Ahead window starts <strong>${optStart}</strong> (${optWin.avg_supply_cents_kwh.toFixed(2)}¢ avg).`;
      } else {
        const bestTimeStr = st.cheapest_hour
          ? formatHourLabel(st.cheapest_hour.hour_local, false)
          : "overnight";
        adv.innerHTML = `Good window: current supply (<strong>${curS.toFixed(1)}¢</strong>) beats or matches the 24h avg (${st.avg_supply_cents_kwh.toFixed(2)}¢). Cheapest hour hit <strong>${st.cheapest_hour?.supply_cents_kwh.toFixed(2)}¢</strong> at ${bestTimeStr}.`;
      }
    }
  }

  // --- Interactive High-DPI ComEd Canvas Chart (24h, Day-Ahead, 5-Min) ------
  function triggerChartAnimation() {
    cancelAnimationFrame(state.chartRaf);
    state.chartAnim = 0;
    const start = performance.now();
    const dur = 560;
    function frame(now) {
      const t = Math.min(1, (now - start) / dur);
      state.chartAnim = 1 - Math.pow(1 - t, 3);
      drawComedCanvas();
      if (t < 1) state.chartRaf = requestAnimationFrame(frame);
    }
    state.chartRaf = requestAnimationFrame(frame);
  }

  function drawComedCanvas() {
    const canvas = $("comed-canvas");
    const comed = state.comed;
    if (!canvas || !comed) return;

    const rect = canvas.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const W = Math.max(300, rect.width - 16);
    const H = Math.max(190, rect.height - 16);
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }

    const ctx = canvas.getContext("2d");
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, W, H);

    const useAllIn = state.rateMode === "allin";
    const adder = Number(comed.config?.delivery_adder_cents_kwh || 0);
    const tab = state.chartTab; // '24h' | 'da' | '5m'

    let rawSeries = [];
    if (tab === "24h") {
      rawSeries = (comed.hourly_24h || []).slice().reverse();
    } else if (tab === "da") {
      rawSeries = (comed.day_ahead?.upcoming || []).slice();
    } else {
      rawSeries = (comed.recent_5min || []).slice().reverse();
    }

    if (!rawSeries.length) {
      ctx.fillStyle = "#64748b";
      ctx.font = '13px "Plus Jakarta Sans", sans-serif';
      ctx.fillText(
        tab === "da"
          ? "Day-Ahead forecast publishes daily (~4:30 PM CT) — check 24h Hourly."
          : "Waiting for ComEd market intervals…",
        W / 2 - 175,
        H / 2
      );
      ctx.restore();
      return;
    }

    const padL = 46;
    const padR = 20;
    const padT = 24;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const vals = rawSeries.map((d) =>
      Number(useAllIn ? d.all_in_cents_kwh : d.supply_cents_kwh)
    );
    const daOverlayVals =
      tab === "24h"
        ? rawSeries.map((d) => {
            const v = useAllIn
              ? d.day_ahead_all_in_cents_kwh
              : d.day_ahead_supply_cents_kwh;
            return v != null ? Number(v) : null;
          })
        : [];
    const validDa = daOverlayVals.filter((v) => v != null);

    const minVal = Math.min(0, ...vals, ...validDa) - 0.8;
    const maxVal = Math.max(4, ...vals, ...validDa) + 1.4;
    const span = Math.max(1, maxVal - minVal);

    const yFor = (v) => padT + ((maxVal - v) / span) * plotH;
    const zeroY = yFor(0);

    // Gridlines & Y labels
    const steps = 5;
    ctx.font = '11px "JetBrains Mono", monospace';
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let i = 0; i <= steps; i++) {
      const gv = minVal + (span * i) / steps;
      const gy = yFor(gv);
      ctx.strokeStyle = "rgba(255,255,255,0.05)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, gy);
      ctx.lineTo(W - padR, gy);
      ctx.stroke();

      ctx.fillStyle = "#64748b";
      ctx.fillText(`${gv.toFixed(1)}¢`, padL - 8, gy);
    }

    // Crisp 0.0¢ Baseline
    ctx.strokeStyle = "rgba(255, 255, 255, 0.22)";
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(padL, zeroY);
    ctx.lineTo(W - padR, zeroY);
    ctx.stroke();

    // 24h Average Dashed Reference Line
    const avg24 =
      comed.stats_24h?.avg_supply_cents_kwh != null
        ? comed.stats_24h.avg_supply_cents_kwh + (useAllIn ? adder : 0)
        : null;
    if (avg24 != null && avg24 >= minVal && avg24 <= maxVal) {
      const avgY = yFor(avg24);
      ctx.save();
      ctx.strokeStyle = "rgba(245, 183, 0, 0.34)";
      ctx.lineWidth = 1;
      ctx.setLineDash([5, 5]);
      ctx.beginPath();
      ctx.moveTo(padL, avgY);
      ctx.lineTo(W - padR, avgY);
      ctx.stroke();
      ctx.setLineDash([]);

      const lbl = `24h avg ${avg24.toFixed(1)}¢`;
      ctx.font = '600 9.5px "JetBrains Mono", monospace';
      const tw = ctx.measureText(lbl).width + 10;
      ctx.fillStyle = "rgba(13, 18, 26, 0.9)";
      ctx.beginPath();
      ctx.roundRect(padL + 6, avgY - 9, tw, 18, 5);
      ctx.fill();
      ctx.strokeStyle = "rgba(245, 183, 0, 0.35)";
      ctx.stroke();
      ctx.fillStyle = "#f5b700";
      ctx.textAlign = "left";
      ctx.fillText(lbl, padL + 11, avgY + 0.5);
      ctx.restore();
    }

    const n = rawSeries.length;
    const anim = state.chartAnim;
    state.chartPoints = [];

    if (tab === "24h" || tab === "da") {
      const slotW = plotW / n;
      const barW = Math.max(6, Math.min(28, slotW * 0.65));

      // Highlight Optimal 4h Window on Day-Ahead tab
      const optWin = tab === "da" ? comed.day_ahead?.optimal_window_4h : null;
      if (optWin) {
        const startIdx = rawSeries.findIndex((x) => x.hour_utc === optWin.start_utc);
        if (startIdx >= 0) {
          const endIdx = Math.min(n - 1, startIdx + (optWin.hours || 4) - 1);
          const bx = padL + slotW * startIdx;
          const bw = slotW * (endIdx - startIdx + 1);
          ctx.fillStyle = "rgba(52, 211, 153, 0.08)";
          ctx.fillRect(bx, padT, bw, plotH);
          ctx.strokeStyle = "rgba(52, 211, 153, 0.32)";
          ctx.strokeRect(bx, padT, bw, plotH);
          ctx.fillStyle = "#34d399";
          ctx.font = '700 9.5px "JetBrains Mono", monospace';
          ctx.textAlign = "center";
          ctx.fillText("BEST CHARGE WINDOW", bx + bw / 2, padT + 11);
        }
      }

      let minIdx = 0;
      let maxIdx = 0;
      vals.forEach((v, i) => {
        if (v < vals[minIdx]) minIdx = i;
        if (v > vals[maxIdx]) maxIdx = i;
      });

      const placedCalloutX = [];

      rawSeries.forEach((item, idx) => {
        const val = vals[idx];
        const cx = padL + slotW * idx + slotW / 2;
        const targetY = yFor(val);
        const curY = zeroY + (targetY - zeroY) * anim;
        const top = Math.min(zeroY, curY);
        const barH = Math.max(2, Math.abs(curY - zeroY));
        const col = rateColor(val);

        if (item.is_current_hour || idx === state.hoveredChartIdx) {
          ctx.fillStyle =
            idx === state.hoveredChartIdx
              ? "rgba(255,255,255,0.06)"
              : "rgba(245,183,0,0.05)";
          ctx.fillRect(cx - slotW / 2, padT, slotW, plotH);
        }

        const grad = ctx.createLinearGradient(0, top, 0, top + barH);
        if (val < 0) {
          grad.addColorStop(0, "rgba(56, 189, 248, 0.42)");
          grad.addColorStop(1, "#38bdf8");
        } else {
          grad.addColorStop(0, col);
          grad.addColorStop(1, "rgba(16, 24, 36, 0.32)");
        }

        ctx.fillStyle = grad;
        ctx.beginPath();
        ctx.roundRect(cx - barW / 2, top, barW, barH, 5);
        ctx.fill();

        ctx.strokeStyle = col;
        ctx.lineWidth = idx === state.hoveredChartIdx || item.is_current_hour ? 2 : 1;
        ctx.beginPath();
        ctx.moveTo(cx - barW / 2 + 2, curY);
        ctx.lineTo(cx + barW / 2 - 2, curY);
        ctx.stroke();

        const isPriority = item.is_current_hour || idx === minIdx || idx === maxIdx;
        if (anim > 0.85 && isPriority) {
          const tooClose = placedCalloutX.some((px) => Math.abs(px - cx) < 38);
          if (!tooClose) {
            placedCalloutX.push(cx);
            ctx.fillStyle = col;
            ctx.font = '600 10.5px "JetBrains Mono", monospace';
            ctx.textAlign = "center";
            const rawLblY = val < 0 ? curY + 12 : curY - 9;
            const lblY = Math.max(padT + 18, Math.min(H - padB - 8, rawLblY));
            const safeX = Math.max(padL + 18, Math.min(W - padR - 18, cx));
            ctx.fillText(`${val.toFixed(1)}¢`, safeX, lblY);
          }
        }

        const stepEvery = n > 18 ? 3 : 2;
        if (idx % stepEvery === 0 || idx === n - 1) {
          const p = parseLocalParts(item.hour_local);
          const hrText = p ? p.axisShort : (item.hour_local || "").slice(11, 16);
          ctx.font = '11px "JetBrains Mono", monospace';
          ctx.fillStyle = item.is_current_hour ? "#f5b700" : "#64748b";
          ctx.textAlign = "center";
          ctx.fillText(item.is_current_hour ? "NOW" : hrText, cx, H - 14);
        }

        state.chartPoints.push({ x: cx, y: curY, val, item, slotW });
      });

      // Overlay subtle dashed Day-Ahead line on 24h chart when available
      if (tab === "24h" && validDa.length >= 2) {
        ctx.save();
        ctx.strokeStyle = "rgba(248, 250, 252, 0.55)";
        ctx.lineWidth = 1.5;
        ctx.setLineDash([4, 4]);
        let started = false;
        ctx.beginPath();
        daOverlayVals.forEach((dv, idx) => {
          if (dv == null) {
            started = false;
            return;
          }
          const cx = padL + slotW * idx + slotW / 2;
          const dy = zeroY + (yFor(dv) - zeroY) * anim;
          if (!started) {
            ctx.moveTo(cx, dy);
            started = true;
          } else {
            ctx.lineTo(cx, dy);
          }
        });
        ctx.stroke();
        ctx.restore();
      }
    } else {
      // 5-Minute Smooth Area + Dynamic Price-Tier Gradient Line
      const stepX = n > 1 ? plotW / (n - 1) : plotW;
      const pts = rawSeries.map((item, idx) => {
        const val = vals[idx];
        const x = padL + stepX * idx;
        const targetY = yFor(val);
        const y = zeroY + (targetY - zeroY) * anim;
        return { x, y, val, item, slotW: Math.max(12, stepX) };
      });
      state.chartPoints = pts;

      const clamp01 = (v) => Math.max(0, Math.min(1, (v - padT) / Math.max(1, plotH)));
      const stop8 = clamp01(yFor(8 + (useAllIn ? adder : 0)));
      const stop3 = clamp01(yFor(3 + (useAllIn ? adder : 0)));
      const stop0 = clamp01(zeroY);

      const areaGrad = ctx.createLinearGradient(0, padT, 0, H - padB);
      areaGrad.addColorStop(0, "rgba(251, 113, 133, 0.24)");
      areaGrad.addColorStop(stop8, "rgba(245, 183, 0, 0.18)");
      areaGrad.addColorStop(stop3, "rgba(52, 211, 153, 0.20)");
      areaGrad.addColorStop(stop0, "rgba(56, 189, 248, 0.14)");
      areaGrad.addColorStop(1, "rgba(56, 189, 248, 0.26)");

      ctx.beginPath();
      ctx.moveTo(pts[0].x, zeroY);
      pts.forEach((p) => ctx.lineTo(p.x, p.y));
      ctx.lineTo(pts[pts.length - 1].x, zeroY);
      ctx.closePath();
      ctx.fillStyle = areaGrad;
      ctx.fill();

      const strokeGrad = ctx.createLinearGradient(0, padT, 0, H - padB);
      strokeGrad.addColorStop(0, "#fb7185");
      strokeGrad.addColorStop(stop8, "#f5b700");
      strokeGrad.addColorStop(stop3, "#34d399");
      strokeGrad.addColorStop(Math.min(1, stop0 + 0.02), "#38bdf8");
      strokeGrad.addColorStop(1, "#38bdf8");

      ctx.beginPath();
      pts.forEach((p, i) => (i === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y)));
      ctx.strokeStyle = strokeGrad;
      ctx.lineWidth = 2.4;
      ctx.lineJoin = "round";
      ctx.stroke();

      pts.forEach((p, idx) => {
        const isLast = idx === pts.length - 1;
        const isHov = idx === state.hoveredChartIdx;
        ctx.beginPath();
        ctx.arc(p.x, p.y, isHov ? 5.5 : isLast ? 4.5 : 2.5, 0, Math.PI * 2);
        ctx.fillStyle = rateColor(p.val);
        ctx.fill();
        if (isLast || isHov) {
          ctx.strokeStyle = "#ffffff";
          ctx.lineWidth = 1.8;
          ctx.stroke();
        }
        if (idx % 6 === 0 || isLast) {
          const parsed = parseLocalParts(p.item.at_local);
          const tText = parsed
            ? `${parsed.hour12}:${parsed.minute}${parsed.ampm.toLowerCase()[0]}`
            : (p.item.at_local || "").slice(11, 16);
          ctx.font = '11px "JetBrains Mono", monospace';
          ctx.fillStyle = isLast ? "#34d399" : "#64748b";
          ctx.textAlign = "center";
          ctx.fillText(tText, p.x, H - 14);
        }
      });
    }

    if (state.hoveredChartIdx >= 0 && state.chartPoints[state.hoveredChartIdx]) {
      const hp = state.chartPoints[state.hoveredChartIdx];
      ctx.strokeStyle = "rgba(255,255,255,0.28)";
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(hp.x, padT);
      ctx.lineTo(hp.x, H - padB);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    ctx.restore();
  }

  // --- Charging Sessions, Monthly Billing Ledger & Breakdown ----------------
  function getFilteredSessions(allSessions) {
    if (state.sessionFilter === "charged") {
      return allSessions.filter((s) => Number(s.energy_kwh || 0) > 0.05);
    }
    if (state.sessionFilter === "home") {
      return allSessions.filter(
        (s) => Number(s.energy_kwh || 0) > 0.05 && (s.is_home_charger || !s.is_public)
      );
    }
    return allSessions;
  }

  function renderMonthlyLedger(ledger, useAllIn) {
    const wrap = $("monthly-ledger-view");
    if (!wrap) return;
    const months = ledger?.months || [];
    const gas = ledger?.ev_vs_gas;
    if (!months.length || !gas) {
      wrap.innerHTML = `<div class="empty-note">No monthly charging history available yet.</div>`;
      return;
    }

    const evUsd = useAllIn ? gas.ev_total_cost_usd : gas.ev_supply_cost_usd;
    const gasSaved = useAllIn ? gas.gas_savings_total_usd : gas.gas_savings_supply_usd;
    const maxMonthKwh = Math.max(1, ...months.map((m) => m.energy_kwh || 0));
    const distLabel =
      state.units === "metric"
        ? `~${Math.round(gas.est_miles_added / KM_TO_MI).toLocaleString()} km`
        : `~${Number(gas.est_miles_added || 0).toLocaleString()} mi`;

    wrap.innerHTML = `
      <div class="gas-savings-banner">
        <div class="gs-left">
          <span class="gs-title">EV vs. Gas SUV Savings (${distLabel} added)</span>
          <span class="gs-sub">Paid <strong>${formatUsd(evUsd)}</strong> on ComEd vs. <strong>${formatUsd(gas.equiv_gas_usd)}</strong> gas ($${gas.gas_price_per_gal.toFixed(2)}/gal · ${gas.ice_mpg} MPG SUV)</span>
        </div>
        <span class="gs-val mono">+${formatUsd(Math.max(0, gasSaved))} saved</span>
      </div>
      <div class="month-rows-list">
        ${months
          .map((m) => {
            const pct = Math.min(100, ((m.energy_kwh || 0) / maxMonthKwh) * 100);
            const mCost = useAllIn ? m.total_cost_usd : m.supply_cost_usd;
            const mAvg = useAllIn ? m.avg_total_cents_kwh : m.avg_supply_cents_kwh;
            const mSaved = useAllIn ? m.gas_savings_total_usd : m.gas_savings_supply_usd;
            return `<div class="month-row">
              <div class="m-label-col">
                <span class="m-title">${m.label}</span>
                <span class="m-sub mono">${m.session_count} sessions</span>
              </div>
              <div class="hbar-track"><div class="hbar-fill" style="width:${pct.toFixed(1)}%"></div></div>
              <div class="sess-metric">
                <span class="sess-metric-val">${m.energy_kwh.toFixed(1)} kWh</span>
                <span class="sess-metric-sub">${mAvg != null ? `${mAvg.toFixed(2)}¢/kWh` : "--"}</span>
              </div>
              <div class="sess-metric">
                <span class="sess-metric-val accent-emerald-text">${formatUsd(mCost)}</span>
                <span class="sess-metric-sub">${useAllIn ? "all-in" : "ComEd supply"}</span>
              </div>
              <div class="sess-metric" style="text-align:right">
                <span class="sess-metric-val accent-cyan-text">+${formatUsd(Math.max(0, mSaved))}</span>
                <span class="sess-metric-sub">vs gas</span>
              </div>
            </div>`;
          })
          .join("")}
      </div>
    `;
  }

  function renderSessionsAndBreakdown() {
    const chg = state.charging;
    const listEl = $("sessions-list");
    const monthWrap = $("monthly-ledger-view");
    const filterTabs = $("session-filter-tabs");
    if (!listEl) return;

    const isMonthly = state.sessionsView === "monthly";
    $("view-tab-sessions").classList.toggle("active", !isMonthly);
    $("view-tab-monthly").classList.toggle("active", isMonthly);
    listEl.hidden = isMonthly;
    if (monthWrap) monthWrap.hidden = !isMonthly;
    if (filterTabs) filterTabs.hidden = isMonthly;

    const useAllIn = state.rateMode === "allin";
    const adder = Number(state.comed?.config?.delivery_adder_cents_kwh || 0);
    const allSessions = chg?.sessions || [];

    const chargedCount = allSessions.filter((s) => Number(s.energy_kwh || 0) > 0.05).length;
    const homeCount = allSessions.filter(
      (s) => Number(s.energy_kwh || 0) > 0.05 && (s.is_home_charger || !s.is_public)
    ).length;
    $("sfilter-charged").textContent = `Charged (${chargedCount})`;
    $("sfilter-home").textContent = `Home (${homeCount})`;
    $("sfilter-all").textContent = `All (${allSessions.length})`;
    document.querySelectorAll("[data-sfilter]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.sfilter === state.sessionFilter);
    });

    const sum = chg?.summary || {};
    if (chg && allSessions.length > 0) {
      const totalKwh = Number(sum.total_energy_kwh || 0);
      const comedSessions = allSessions.filter((s) => s.comed != null);
      const comedKwh = comedSessions.reduce((acc, s) => acc + Number(s.energy_kwh || 0), 0);
      const supplyUsd = Number(sum.comed_supply_cost_usd ?? sum.comed_total_cost_usd ?? 0);
      const totalUsd = Number(sum.comed_total_cost_usd ?? 0);
      const shownComedUsd = useAllIn ? totalUsd : supplyUsd;
      const shownAvgCents =
        comedKwh > 0 ? (shownComedUsd * 100) / comedKwh : sum.comed_avg_cents_kwh;

      $("sum-cost-label").textContent =
        useAllIn && adder > 0 ? "ComEd All-In Total" : "ComEd Supply Total";
      tweenNumber("sum-total-kwh", totalKwh, 1, (v) => `${v.toFixed(1)} kWh`);
      $("sum-session-count").textContent = `${chargedCount} active sessions`;
      tweenNumber("sum-comed-usd", shownComedUsd, 2, formatUsd);
      $("sum-priced-note").textContent = `${comedSessions.length} ComEd-priced`;
      $("sum-avg-rate").textContent =
        shownAvgCents != null ? `${shownAvgCents.toFixed(2)}¢/kWh` : "--¢/kWh";
      $("sum-rate-basis-sub").textContent =
        useAllIn && adder > 0 ? `Includes +${adder.toFixed(1)}¢ adder` : "Weighted supply avg";

      const benchmarkCents = FLAT_SUPPLY_BENCHMARK_CENTS + (useAllIn ? adder : 0);
      const flatUsd = (comedKwh * benchmarkCents) / 100;
      const savedUsd = flatUsd - shownComedUsd;
      tweenNumber("sum-est-savings", savedUsd, 2, (v) =>
        v >= 0 ? `+$${v.toFixed(2)}` : formatUsd(v)
      );
      $("sum-savings-sub").textContent = `vs ~${benchmarkCents.toFixed(1)}¢ flat rate`;

      $("sessions-sync-badge").textContent = chg._preview
        ? "Demo · Live ComEd Rates"
        : chg.rivian_sync?.ok
        ? "Rivian Cloud + Local Synced"
        : "Local Recorder Active";
    } else {
      tweenNumber("sum-total-kwh", 0, 1, (v) => `${v.toFixed(1)} kWh`);
      $("sum-session-count").textContent = "0 sessions";
      tweenNumber("sum-comed-usd", 0, 2, formatUsd);
      $("sum-priced-note").textContent = "--";
      $("sum-avg-rate").textContent = "--¢/kWh";
      tweenNumber("sum-est-savings", 0, 2, formatUsd);
      $("sessions-sync-badge").textContent = state.health?.rivian_logged_in
        ? "Connected · 0 Sessions"
        : "Sign In to Sync";
      listEl.innerHTML = `<div class="empty-note">${
        state.health?.rivian_logged_in
          ? "No charging sessions recorded yet. Plug in your R2 while Route Garage is running to capture hour-by-hour kWh and ComEd costs."
          : "Connect your Rivian account above to import your R2's cloud charging history and match every session with ComEd hourly prices."
      }</div>`;
      renderMonthlyLedger(null, useAllIn);
      renderBreakdownCard([], null);
      return;
    }

    renderMonthlyLedger(chg.monthly_ledger, useAllIn);

    const sessions = getFilteredSessions(allSessions);
    if (!sessions.length) {
      listEl.innerHTML = `<div class="empty-note">No sessions match this filter. Switch to <strong>All</strong> above.</div>`;
      renderBreakdownCard(allSessions, null);
      return;
    }

    if (state.expandedSessionIdx != null && state.expandedSessionIdx >= sessions.length) {
      state.expandedSessionIdx = 0;
    }

    listEl.innerHTML = sessions
      .map((s, idx) => {
        const isExp = state.expandedSessionIdx === idx;
        const kwh = Number(s.energy_kwh || 0);
        const isZeroPlug = kwh <= 0.05;

        const sessUsd = s.comed
          ? useAllIn
            ? s.comed.total_cost_usd
            : s.comed.supply_cost_usd
          : s.cost;
        const costStr = isZeroPlug ? "$0.00" : sessUsd != null ? formatUsd(sessUsd) : "--";

        const sessRate = s.comed
          ? useAllIn
            ? s.comed.avg_total_cents_kwh
            : s.comed.avg_supply_cents_kwh
          : null;
        const rateStr = isZeroPlug
          ? "--"
          : sessRate != null
          ? `${sessRate.toFixed(2)}¢/kWh`
          : s.is_public
          ? "Public Rate"
          : "--";

        const durStr =
          s.start_soc_pct != null && s.end_soc_pct != null
            ? `${Math.round(s.start_soc_pct)}% → ${Math.round(s.end_soc_pct)}%`
            : s.active_charging_minutes
            ? `${formatDuration(s.active_charging_minutes)} active`
            : s.plugged_minutes
            ? `${formatDuration(s.plugged_minutes)} plugged`
            : null;

        const distAdded = formatDist(s.range_added_km, s.range_added_mi);
        const chargerLabel = s.is_public
          ? s.vendor || "Public Charger"
          : s.charger_type === "WALLBOX"
          ? "Home · Wallbox"
          : s.is_home_charger
          ? "Home AC"
          : s.vendor || "AC Charge";

        const badgeClass = isZeroPlug
          ? "muted"
          : s.cost_source === "comed"
          ? "comed"
          : "public";
        const badgeText = isZeroPlug
          ? "Brief Plug-In"
          : s.cost_source === "comed"
          ? "ComEd Hourly"
          : s.is_public
          ? "Public"
          : chargerLabel;

        const hourlyRows = s.comed?.hourly || [];
        const maxHourKwh = Math.max(0.1, ...hourlyRows.map((h) => h.kwh || 0));

        const minC = s.comed?.min_supply_cents_kwh;
        const maxC = s.comed?.max_supply_cents_kwh;
        const rangeSpread =
          minC != null && maxC != null
            ? `Spread: ${(minC + (useAllIn ? adder : 0)).toFixed(2)}¢ – ${(maxC + (useAllIn ? adder : 0)).toFixed(2)}¢`
            : "";

        const receiptHtml = isExp
          ? `<div class="session-receipt">
              <div class="receipt-header">
                <span>${hourlyRows.length}h ComEd Breakdown (${s.comed?.pricing_basis === "hourly_buckets" ? "Live kWh Buckets" : "Proportional Window"})</span>
                <span class="mono">${[
                  rangeSpread,
                  s.max_power_kw ? `Peak ${s.max_power_kw} kW` : "",
                  distAdded ? `+${distAdded}` : "",
                ]
                  .filter(Boolean)
                  .join(" · ")}</span>
              </div>
              ${
                hourlyRows.length
                  ? `<div class="hourly-bars">
                      ${hourlyRows
                        .map((h) => {
                          const pct = Math.min(100, ((h.kwh || 0) / maxHourKwh) * 100);
                          const cRate = useAllIn ? h.all_in_cents_kwh : h.supply_cents_kwh;
                          const cUsd = useAllIn ? h.total_cost_usd : h.supply_cost_usd;
                          return `<div class="hbar-row">
                            <span class="mono">${formatHourLabel(h.hour_local, true)}</span>
                            <div class="hbar-track"><div class="hbar-fill" style="width:${pct.toFixed(1)}%"></div></div>
                            <span class="mono">${h.kwh.toFixed(2)} kWh</span>
                            <span class="mono" style="color:${rateColor(cRate)}">${cRate.toFixed(2)}¢</span>
                            <span class="mono" style="text-align:right">${formatUsd(cUsd)}</span>
                          </div>`;
                        })
                        .join("")}
                    </div>`
                  : `<div class="empty-note">${
                      isZeroPlug
                        ? "Brief plug-in with 0.0 kWh transferred."
                        : "Public session or historical window outside ComEd feed."
                    }</div>`
              }
            </div>`
          : "";

        return `<div class="session-row ${isExp ? "expanded" : ""}" data-idx="${idx}">
          <button type="button" class="session-summary-btn" data-toggle-idx="${idx}">
            <div class="sess-when">
              <span class="sess-date">${formatSessionDate(s.start_local, s.start_at)}</span>
              <div class="sess-badges">
                <span class="mini-badge ${badgeClass}">${badgeText}</span>
                ${durStr ? `<span class="mini-badge">${durStr}</span>` : ""}
              </div>
            </div>
            <div class="sess-metric">
              <span class="sess-metric-val">+${kwh.toFixed(1)} kWh</span>
              <span class="sess-metric-sub">${distAdded ? `+${distAdded}` : chargerLabel}</span>
            </div>
            <div class="sess-metric">
              <span class="sess-metric-val ${isZeroPlug ? "" : "accent-emerald-text"}">${costStr}</span>
              <span class="sess-metric-sub">${
                s.comed
                  ? useAllIn && adder > 0
                    ? `Supply ${formatUsd(s.comed.supply_cost_usd)}`
                    : "ComEd supply"
                  : s.vendor || "Session cost"
              }</span>
            </div>
            <div class="sess-metric">
              <span class="sess-metric-val">${rateStr}</span>
              <span class="sess-metric-sub">${isZeroPlug ? "no charge" : "avg rate"}</span>
            </div>
            <span class="sess-chevron">▾</span>
          </button>
          ${receiptHtml}
        </div>`;
      })
      .join("");

    const selected =
      state.expandedSessionIdx != null ? sessions[state.expandedSessionIdx] : null;
    renderBreakdownCard(allSessions, selected);
  }

  // --- Smart Donut Card: Rate Tier Mix & R2 Subsystems ----------------------
  function renderBreakdownCard(allSessions, selectedSession) {
    const segGroup = $("donut-segments");
    const legEl = $("donut-legend");
    const footnote = $("breakdown-footnote");
    const scopeBtn = $("btn-toggle-bd-scope");
    if (!segGroup || !legEl) return;

    $("bd-mode-rates").classList.toggle("active", state.breakdownMode === "rates");
    $("bd-mode-subsystems").classList.toggle("active", state.breakdownMode === "subsystems");
    $("breakdown-heading").textContent =
      state.breakdownMode === "rates" ? "kWh by ComEd Rate Tier" : "Where Your kWh Went";

    const canScopeSession = Boolean(selectedSession && Number(selectedSession.energy_kwh || 0) > 0);
    if (!canScopeSession) state.breakdownScope = "all";

    const targetSessions =
      state.breakdownScope === "session" && selectedSession
        ? [selectedSession]
        : allSessions.filter((s) => Number(s.energy_kwh || 0) > 0.05);

    $("breakdown-scope-label").textContent =
      state.breakdownScope === "session" && selectedSession
        ? formatSessionDate(selectedSession.start_local, selectedSession.start_at)
        : `All Sessions (${targetSessions.length})`;

    if (scopeBtn) {
      scopeBtn.hidden = !canScopeSession;
      scopeBtn.textContent =
        state.breakdownScope === "session" ? "View All Sessions" : "Inspect Selected";
    }

    let parts = [];
    if (state.breakdownMode === "rates") {
      let neg = 0;
      let low = 0;
      let mod = 0;
      let high = 0;
      let other = 0;

      targetSessions.forEach((s) => {
        const hrs = s.comed?.hourly;
        if (hrs && hrs.length) {
          hrs.forEach((h) => {
            const k = Number(h.kwh || 0);
            const r = Number(h.supply_cents_kwh);
            if (r < 0) neg += k;
            else if (r <= 3.0) low += k;
            else if (r <= 8.0) mod += k;
            else high += k;
          });
        } else {
          other += Number(s.energy_kwh || 0);
        }
      });

      parts = [
        { label: "Sub-Zero (<0¢ Paid)", color: "#38bdf8", val: neg },
        { label: "Low Off-Peak (0–3¢)", color: "#34d399", val: low },
        { label: "Moderate (3–8¢)", color: "#f5b700", val: mod },
        { label: "Peak (>8¢)", color: "#fb7185", val: high },
      ];
      if (other > 0.05) {
        parts.push({ label: "Public / Unpriced", color: "#64748b", val: other });
      }
      if (footnote) {
        const offPeakPct =
          neg + low + mod + high > 0
            ? Math.round(((neg + low) / (neg + low + mod + high)) * 100)
            : 0;
        footnote.hidden = targetSessions.length === 0;
        footnote.textContent = `${offPeakPct}% of ComEd charging occurred at ≤ 3.0¢/kWh supply.`;
      }
    } else {
      const agg = { pack_kwh: 0, thermal_kwh: 0, system_kwh: 0, outlets_kwh: 0 };
      let hasAnyBreakdown = false;
      targetSessions.forEach((s) => {
        if (s.breakdown) {
          hasAnyBreakdown = true;
          agg.pack_kwh += Number(s.breakdown.pack_kwh || 0);
          agg.thermal_kwh += Number(s.breakdown.thermal_kwh || 0);
          agg.system_kwh += Number(s.breakdown.system_kwh || 0);
          agg.outlets_kwh += Number(s.breakdown.outlets_kwh || 0);
        }
      });

      parts = [
        { label: "Battery Pack", color: "#34d399", val: agg.pack_kwh },
        { label: "Thermal / HVAC", color: "#38bdf8", val: agg.thermal_kwh },
        { label: "Vehicle Electronics", color: "#f5b700", val: agg.system_kwh },
        { label: "120V / Gear Outlets", color: "#fb7185", val: agg.outlets_kwh },
      ];

      if (footnote) {
        footnote.hidden = hasAnyBreakdown;
        footnote.textContent =
          "Cloud history reports total kWh only. Subsystem splits (Pack vs HVAC) record live when charging while Route Garage is running.";
      }
    }

    const total = parts.reduce((acc, p) => acc + p.val, 0);
    tweenNumber("donut-total-kwh", total, 1);

    let cumOffset = 0;
    const activeParts = parts.filter((p) => p.val > 0.01 && total > 0);
    segGroup.innerHTML = activeParts
      .map((p) => {
        const len = (p.val / total) * DONUT_CIRCUMFERENCE;
        const gap = activeParts.length > 1 ? 2 : 0;
        const dash = `${Math.max(0, len - gap).toFixed(2)} ${DONUT_CIRCUMFERENCE.toFixed(2)}`;
        const off = (-cumOffset).toFixed(2);
        cumOffset += len;
        return `<circle class="donut-seg" cx="70" cy="70" r="50" fill="none" stroke="${p.color}" stroke-width="16" stroke-dasharray="${dash}" stroke-dashoffset="${off}" />`;
      })
      .join("");

    legEl.innerHTML = parts
      .map((p) => {
        const pct = total > 0 ? Math.round((p.val / total) * 100) : 0;
        return `<div class="dleg-row">
          <span class="dleg-left"><i class="dleg-dot" style="background:${p.color}"></i>${p.label}</span>
          <span class="mono">${p.val.toFixed(1)} kWh (${pct}%)</span>
        </div>`;
      })
      .join("");
  }

  // --- Alerts & Watchdog Renderer -------------------------------------------
  function renderAlerts() {
    const al = state.alerts;
    if (!al) return;

    const activeSet = new Set(al.active || []);
    const settings = al.settings || {};
    $("g-locks").className = `g-dot ${activeSet.has("unlocked") ? "warn" : "ok"}`;
    $("g-locks-text").textContent = settings.left_unlocked_minutes
      ? `Locks (${settings.left_unlocked_minutes}m)`
      : "Locks Watch";

    $("g-openings").className = `g-dot ${activeSet.has("open") ? "warn" : "ok"}`;
    $("g-openings-text").textContent = settings.left_open_minutes
      ? `Closures (${settings.left_open_minutes}m)`
      : "Closures Watch";

    $("g-battery").className = `g-dot ${activeSet.has("low_battery") ? "warn" : "ok"}`;
    $("g-battery-text").textContent = `Low SOC (<${settings.low_battery_pct || 20}%)`;

    const emailOn = Boolean(al.email_info?.configured || String(al.email || "").startsWith("on"));
    const ntfyOn = Boolean(settings.ntfy_topic);
    $("g-email").className = "g-dot ok";
    const channels = ["macOS"];
    if (ntfyOn) channels.push("ntfy");
    if (emailOn) channels.push("Email");
    $("g-email-text").textContent = channels.join(" + ");

    const list = $("alerts-list");
    const recent = al.recent || [];
    if (!recent.length) {
      const plugNote = settings.plug_reminder_enabled
        ? ` Bedtime plug reminder armed (${settings.plug_reminder_hour}:00 < ${settings.plug_reminder_below_soc_pct}%).`
        : "";
      list.innerHTML = `<div class="empty-note">All clear — watchdog active.${plugNote} Click <strong>Test Alert</strong> to verify delivery.</div>`;
      return;
    }

    list.innerHTML = recent
      .slice(0, 8)
      .map((r) => {
        const dt = r.at ? new Date(r.at) : null;
        const timeStr = dt
          ? dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
          : "";
        return `<div class="alert-item">
          <div class="alert-item-top">
            <span>${r.title}</span>
            <span class="alert-item-time">${timeStr}</span>
          </div>
          <div class="alert-item-body">${r.body}</div>
        </div>`;
      })
      .join("");
  }

  function renderAll(animateChart = false) {
    renderTopAndVehicle();
    renderComedHero();
    if (animateChart) triggerChartAnimation();
    else drawComedCanvas();
    renderSessionsAndBreakdown();
    renderAlerts();
  }

  // --- Chart Pointer / Touch Scrubber Helper --------------------------------
  function handleChartScrub(clientX) {
    const canvas = $("comed-canvas");
    const tooltip = $("comed-tooltip");
    if (!canvas || !tooltip || !state.chartPoints.length) return;

    const rect = canvas.getBoundingClientRect();
    const mx = clientX - rect.left;

    let bestIdx = 0;
    let bestDist = Infinity;
    state.chartPoints.forEach((p, i) => {
      const d = Math.abs(p.x - mx);
      if (d < bestDist) {
        bestDist = d;
        bestIdx = i;
      }
    });

    if (state.hoveredChartIdx !== bestIdx) {
      state.hoveredChartIdx = bestIdx;
      drawComedCanvas();
    }

    const pt = state.chartPoints[bestIdx];
    const it = pt.item;
    const supply = Number(it.supply_cents_kwh);
    const allIn = Number(it.all_in_cents_kwh);
    const shown = state.rateMode === "allin" ? allIn : supply;
    const perHr11kw = (11.2 * shown) / 100;
    const rawStamp = it.hour_local || it.at_local;
    const prettyStamp = formatHourLabel(rawStamp, true);
    const daSup = it.day_ahead_supply_cents_kwh;

    tooltip.innerHTML = `
      <div class="tt-time">${prettyStamp}${it.is_current_hour ? " · CURRENT HOUR" : state.chartTab === "da" ? " · DAY-AHEAD" : ""}</div>
      <div class="tt-price-row">
        <span style="color:${rateColor(shown)}">${shown.toFixed(2)}¢/kWh</span>
        <span>${shown < 0 ? "⚡ CREDIT" : ""}</span>
      </div>
      <div class="tt-meta">
        <span>Supply: ${supply.toFixed(2)}¢ · All-In: ${allIn.toFixed(2)}¢</span>
        ${daSup != null && state.chartTab === "24h" ? `<span>Day-Ahead Forecast: ${Number(daSup).toFixed(2)}¢</span>` : ""}
        <span>11.2 kW Wallbox: ${formatUsd(perHr11kw)}/hr</span>
      </div>
    `;
    tooltip.hidden = false;

    const stageW = canvas.parentElement.clientWidth;
    const leftPos = Math.min(stageW - 216, Math.max(10, pt.x - 100));
    const topPos = Math.max(8, pt.y - 104);
    tooltip.style.transform = `translate(${leftPos}px, ${topPos}px)`;
  }

  // --- Event Listeners & Interactions ---------------------------------------
  function bindEvents() {
    $("btn-units").addEventListener("click", () => {
      state.units = state.units === "imperial" ? "metric" : "imperial";
      localStorage.setItem("rg_units", state.units);
      renderAll(false);
    });

    $("veh-location").addEventListener("click", () => {
      if (!state.car || state.car._preview) return;
      state.showCoords = !state.showCoords;
      renderTopAndVehicle();
    });

    $("btn-demo-toggle").addEventListener("click", () => {
      state.demoMode = !state.demoMode;
      fetchAll(false);
    });

    $("btn-copy-cmd").addEventListener("click", async () => {
      const cmd = "./login.sh";
      try {
        await navigator.clipboard.writeText(cmd);
        showToast("Copied ./login.sh command — paste in Terminal!");
      } catch {
        showToast(cmd);
      }
    });

    $("btn-refresh").addEventListener("click", () => fetchAll(true));

    ["mode-supply", "mode-allin"].forEach((id) => {
      $(id).addEventListener("click", () => {
        state.rateMode = $(id).dataset.mode;
        localStorage.setItem("rg_rate_mode", state.rateMode);
        renderAll(true);
      });
    });

    document.querySelectorAll(".plan-pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        state.chargePlan = pill.dataset.plan;
        renderComedHero();
      });
    });

    // 3-Tab Price Chart: 24h Hourly | Day-Ahead | 5-Min (3h)
    const setChartTab = (tab, title) => {
      state.chartTab = tab;
      $("tab-chart-24h").classList.toggle("active", tab === "24h");
      $("tab-chart-da").classList.toggle("active", tab === "da");
      $("tab-chart-5m").classList.toggle("active", tab === "5m");
      $("chart-title").textContent = title;
      state.hoveredChartIdx = -1;
      $("comed-tooltip").hidden = true;
      triggerChartAnimation();
    };
    $("tab-chart-24h").addEventListener("click", () =>
      setChartTab("24h", "24-Hour ComEd Real-Time vs. Day-Ahead Curve")
    );
    $("tab-chart-da").addEventListener("click", () =>
      setChartTab("da", "Upcoming PJM / ComEd Day-Ahead Forecast & Optimal Window")
    );
    $("tab-chart-5m").addEventListener("click", () =>
      setChartTab("5m", "Live 5-Minute PJM / ComEd Stream (Last 3 Hours)")
    );

    const canvas = $("comed-canvas");
    const tooltip = $("comed-tooltip");
    canvas.addEventListener("mousemove", (e) => handleChartScrub(e.clientX));
    canvas.addEventListener(
      "touchstart",
      (e) => {
        if (e.touches[0]) handleChartScrub(e.touches[0].clientX);
      },
      { passive: true }
    );
    canvas.addEventListener(
      "touchmove",
      (e) => {
        if (e.touches[0]) handleChartScrub(e.touches[0].clientX);
      },
      { passive: true }
    );
    const clearChartHover = () => {
      state.hoveredChartIdx = -1;
      tooltip.hidden = true;
      drawComedCanvas();
    };
    canvas.addEventListener("mouseleave", clearChartHover);
    canvas.addEventListener("touchend", () => setTimeout(clearChartHover, 1800));
    window.addEventListener("resize", () => drawComedCanvas());

    document.querySelectorAll(".car-zone").forEach((zone) => {
      zone.addEventListener("mouseenter", () => {
        state.hoveredPart = zone.dataset.part;
        $("closure-text").textContent = zone.dataset.status || zone.dataset.part;
      });
      zone.addEventListener("mouseleave", () => {
        state.hoveredPart = null;
        renderTopAndVehicle();
      });
    });

    // Sessions vs By Month view switcher
    $("view-tab-sessions").addEventListener("click", () => {
      state.sessionsView = "sessions";
      renderSessionsAndBreakdown();
    });
    $("view-tab-monthly").addEventListener("click", () => {
      state.sessionsView = "monthly";
      renderSessionsAndBreakdown();
    });

    document.querySelectorAll("[data-sfilter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.sessionFilter = btn.dataset.sfilter;
        state.expandedSessionIdx = 0;
        renderSessionsAndBreakdown();
      });
    });

    $("sessions-list").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-toggle-idx]");
      if (!btn) return;
      const idx = Number(btn.dataset.toggleIdx);
      if (state.expandedSessionIdx === idx) {
        state.expandedSessionIdx = null;
        state.breakdownScope = "all";
      } else {
        state.expandedSessionIdx = idx;
        state.breakdownScope = "session";
      }
      renderSessionsAndBreakdown();
    });

    ["bd-mode-rates", "bd-mode-subsystems"].forEach((id) => {
      $(id).addEventListener("click", () => {
        state.breakdownMode = $(id).dataset.bdmode;
        renderSessionsAndBreakdown();
      });
    });
    $("btn-toggle-bd-scope").addEventListener("click", () => {
      state.breakdownScope = state.breakdownScope === "session" ? "all" : "session";
      renderSessionsAndBreakdown();
    });

    $("btn-test-toast").addEventListener("click", async () => {
      const btn = $("btn-test-toast");
      btn.disabled = true;
      try {
        const res = await fetch("/alerts/test", { method: "POST" });
        if (res.ok) {
          showToast("Test alert dispatched!");
          const aRes = await fetch("/alerts");
          if (aRes.ok) {
            state.alerts = await aRes.json();
            renderAlerts();
          }
        }
      } finally {
        btn.disabled = false;
      }
    });

    // Settings Drawer (2 Tabs: Pricing & Account | Watchdog & Push)
    const setDrawerTab = (tab) => {
      state.drawerTab = tab;
      $("dtab-pricing").classList.toggle("active", tab === "pricing");
      $("dtab-watchdog").classList.toggle("active", tab === "watchdog");
      $("comed-config-form").hidden = tab !== "pricing";
      $("alerts-config-form").hidden = tab !== "watchdog";
    };
    $("dtab-pricing").addEventListener("click", () => setDrawerTab("pricing"));
    $("dtab-watchdog").addEventListener("click", () => setDrawerTab("watchdog"));

    const populateDrawer = () => {
      const loggedIn = Boolean(state.health?.rivian_logged_in);
      const vehName = state.car?.vehicle?.name || state.health?.vehicle || "Rivian R2";
      const vin6 = state.car?.vehicle?.vin_last6;
      $("settings-acc-title").textContent = loggedIn
        ? `${vehName} · Connected`
        : "Not Signed In";
      $("settings-acc-sub").textContent = loggedIn
        ? `Feed: ${state.health?.alerts_feed || "active"}${vin6 ? ` · VIN …${vin6}` : ""}`
        : "Local encrypted session not configured";
      $("btn-logout-rivian").hidden = !loggedIn;
      $("btn-settings-login").hidden = loggedIn;

      const cfg = state.comed?.config || {};
      $("inp-adder").value = cfg.delivery_adder_cents_kwh ?? 0;
      $("inp-home-only").checked = cfg.home_only !== false;
      $("inp-alert-below").value = cfg.alert_below_cents != null ? cfg.alert_below_cents : "";
      $("inp-alert-spike").value =
        cfg.spike_alert_charging_cents != null ? cfg.spike_alert_charging_cents : "";

      const alSet = state.alerts?.settings || {};
      $("inp-low-soc").value = alSet.low_battery_pct ?? 20;
      $("inp-unlock-min").value = alSet.left_unlocked_minutes ?? 10;
      $("inp-open-min").value = alSet.left_open_minutes ?? 10;
      $("inp-plug-remind").checked = Boolean(alSet.plug_reminder_enabled);
      $("inp-plug-hour").value = alSet.plug_reminder_hour ?? 21;
      $("inp-plug-soc").value = alSet.plug_reminder_below_soc_pct ?? 50;
      $("inp-ntfy-topic").value = alSet.ntfy_topic || "";

      const emInfo = state.alerts?.email_info || {};
      $("email-status-label").textContent = emInfo.configured
        ? `Active → ${emInfo.to || "configured"}`
        : "Not configured";
      $("inp-em-from").value = emInfo.from || "";
      $("inp-em-to").value = emInfo.to || "";
      $("inp-em-pass").value = "";
      $("btn-clear-email").hidden = !emInfo.configured;
      $("email-setup-fields").hidden = true;
    };

    const openDrawer = (tab = "pricing") => {
      populateDrawer();
      setDrawerTab(tab);
      $("settings-backdrop").hidden = false;
    };
    const closeDrawer = () => {
      $("settings-backdrop").hidden = true;
    };

    $("btn-open-settings").addEventListener("click", () => openDrawer("pricing"));
    if ($("btn-inline-adder")) {
      $("btn-inline-adder").addEventListener("click", () => {
        openDrawer("pricing");
        setTimeout(() => $("inp-adder").focus(), 60);
      });
    }
    $("btn-close-settings").addEventListener("click", closeDrawer);
    $("btn-cancel-settings").addEventListener("click", closeDrawer);
    $("btn-cancel-alerts").addEventListener("click", closeDrawer);
    $("settings-backdrop").addEventListener("click", (e) => {
      if (e.target === $("settings-backdrop")) closeDrawer();
    });

    document.querySelectorAll(".preset-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        $("inp-adder").value = chip.dataset.adder;
      });
    });

    $("comed-config-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const adderVal = parseFloat($("inp-adder").value);
      const belowRaw = $("inp-alert-below").value.trim();
      const spikeRaw = $("inp-alert-spike").value.trim();

      const payload = {
        delivery_adder_cents_kwh: Number.isNaN(adderVal) ? 0.0 : adderVal,
        home_only: $("inp-home-only").checked,
        alert_below_cents: belowRaw === "" ? null : parseFloat(belowRaw),
        spike_alert_charging_cents: spikeRaw === "" ? null : parseFloat(spikeRaw),
      };

      const res = await fetch("/comed/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        if (payload.delivery_adder_cents_kwh > 0) {
          state.rateMode = "allin";
          localStorage.setItem("rg_rate_mode", "allin");
        }
        closeDrawer();
        showToast("ComEd pricing rules saved!");
        await fetchAll(false);
      }
    });

    $("alerts-config-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = {
        low_battery_pct: parseInt($("inp-low-soc").value, 10) || 20,
        left_unlocked_minutes: parseInt($("inp-unlock-min").value, 10) || 10,
        left_open_minutes: parseInt($("inp-open-min").value, 10) || 10,
        plug_reminder_enabled: $("inp-plug-remind").checked,
        plug_reminder_hour: parseInt($("inp-plug-hour").value, 10) || 21,
        plug_reminder_below_soc_pct: parseInt($("inp-plug-soc").value, 10) || 50,
        ntfy_topic: $("inp-ntfy-topic").value.trim(),
      };
      const res = await fetch("/alerts/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (res.ok) {
        const data = await res.json();
        state.alerts = data.summary;
        renderAlerts();
        closeDrawer();
        showToast("Watchdog & push alert settings saved!");
      }
    });

    $("btn-toggle-email-form").addEventListener("click", () => {
      $("email-setup-fields").hidden = !$("email-setup-fields").hidden;
    });

    $("btn-save-email").addEventListener("click", async () => {
      const sender = $("inp-em-from").value.trim();
      const recipient = $("inp-em-to").value.trim();
      const password = $("inp-em-pass").value.trim();
      if (!sender || !recipient || !password) {
        showToast("Fill in sender, recipient, and App Password.");
        return;
      }
      const res = await fetch("/alerts/email", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sender, recipient, password }),
      });
      $("inp-em-pass").value = "";
      if (res.ok) {
        const data = await res.json();
        state.alerts = data.summary;
        populateDrawer();
        renderAlerts();
        showToast("Email alert credentials saved locally!");
      }
    });

    $("btn-clear-email").addEventListener("click", async () => {
      const res = await fetch("/alerts/email", { method: "DELETE" });
      if (res.ok) {
        const data = await res.json();
        state.alerts = data.summary;
        populateDrawer();
        renderAlerts();
        showToast("Email alerts removed.");
      }
    });

    $("btn-logout-rivian").addEventListener("click", async () => {
      if (!window.confirm("Disconnect this Rivian session from Route Garage?")) return;
      const res = await fetch("/auth/logout", { method: "POST" });
      if (res.ok) {
        closeDrawer();
        showToast("Disconnected Rivian session.");
        await fetchAll(false);
      }
    });

    // Rivian In-Browser Login Flow
    const setLoginStepUI = (stepNum) => {
      $("login-step-creds").hidden = stepNum !== 1;
      $("login-step-otp").hidden = stepNum !== 2;
      $("login-step-vehicles").hidden = stepNum !== 3;
      $("astep-1").classList.toggle("active", stepNum === 1);
      $("astep-2").classList.toggle("active", stepNum === 2);
      $("astep-3").classList.toggle("active", stepNum === 3);
    };

    const showLoginError = (msg) => {
      const box = $("login-error");
      box.textContent = msg || "";
      box.hidden = !msg;
    };

    const openLogin = () => {
      closeDrawer();
      showLoginError("");
      setLoginStepUI(1);
      $("inp-riv-pass").value = "";
      $("inp-riv-otp").value = "";
      $("login-backdrop").hidden = false;
      setTimeout(() => $("inp-riv-email").focus(), 60);
    };

    const closeLogin = () => {
      $("login-backdrop").hidden = true;
    };

    const handleAuthResult = async (data) => {
      if (data.status === "otp_required") {
        setLoginStepUI(2);
        setTimeout(() => $("inp-riv-otp").focus(), 60);
      } else if (data.status === "select_vehicle") {
        setLoginStepUI(3);
        const vList = $("vehicle-choices-list");
        vList.innerHTML = (data.vehicles || [])
          .map(
            (v) =>
              `<button type="button" class="primary-btn" data-veh-idx="${v.index}" style="justify-content:space-between;width:100%">
                <span>${v.name} (${v.model_year || ""} ${v.model || "R2"})</span>
                <span class="mono">VIN …${v.vin_last6 || ""}</span>
              </button>`
          )
          .join("");
      } else if (data.status === "authenticated") {
        state.demoMode = false;
        closeLogin();
        showToast(`Connected to ${data.vehicle?.name || "your Rivian"}!`);
        await fetchAll(false);
      }
    };

    $("pill-rivian").addEventListener("click", () => {
      if (state.health?.rivian_logged_in) openDrawer("pricing");
      else openLogin();
    });
    if ($("btn-open-login")) $("btn-open-login").addEventListener("click", openLogin);
    if ($("btn-banner-login")) $("btn-banner-login").addEventListener("click", openLogin);
    if ($("btn-settings-login")) $("btn-settings-login").addEventListener("click", openLogin);
    $("btn-close-login").addEventListener("click", closeLogin);
    $("btn-otp-back").addEventListener("click", () => {
      showLoginError("");
      setLoginStepUI(1);
      setTimeout(() => $("inp-riv-pass").focus(), 60);
    });
    $("login-backdrop").addEventListener("click", (e) => {
      if (e.target === $("login-backdrop")) closeLogin();
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!$("login-backdrop").hidden) closeLogin();
        if (!$("settings-backdrop").hidden) closeDrawer();
      }
    });

    $("login-step-creds").addEventListener("submit", async (e) => {
      e.preventDefault();
      showLoginError("");
      const btn = $("btn-submit-creds");
      btn.disabled = true;
      btn.textContent = "Signing in…";
      try {
        const res = await fetch("/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            email: $("inp-riv-email").value.trim(),
            password: $("inp-riv-pass").value,
          }),
        });
        $("inp-riv-pass").value = "";
        const data = await res.json();
        if (!res.ok) {
          showLoginError(data.detail || "Sign-in failed.");
          return;
        }
        await handleAuthResult(data);
      } catch {
        showLoginError("Could not connect to local server.");
      } finally {
        btn.disabled = false;
        btn.textContent = "Continue";
      }
    });

    $("login-step-otp").addEventListener("submit", async (e) => {
      e.preventDefault();
      showLoginError("");
      const btn = $("btn-submit-otp");
      btn.disabled = true;
      btn.textContent = "Verifying…";
      try {
        const res = await fetch("/auth/otp", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ code: $("inp-riv-otp").value.trim() }),
        });
        const data = await res.json();
        if (!res.ok) {
          showLoginError(data.detail || "Invalid verification code.");
          return;
        }
        await handleAuthResult(data);
      } catch {
        showLoginError("Could not connect to local server.");
      } finally {
        btn.disabled = false;
        btn.textContent = "Verify & Connect R2";
      }
    });

    $("vehicle-choices-list").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-veh-idx]");
      if (!btn) return;
      showLoginError("");
      const res = await fetch("/auth/select-vehicle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ index: Number(btn.dataset.vehIdx) }),
      });
      const data = await res.json();
      if (!res.ok) {
        showLoginError(data.detail || "Could not select vehicle.");
        return;
      }
      await handleAuthResult(data);
    });

    // Gentle fallback sync (SSE streams instant live deltas in between)
    setInterval(() => {
      if (document.visibilityState === "visible") fetchAll(false);
    }, 60000);
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    fetchAll(false);
    connectSSE();
  });
})();
