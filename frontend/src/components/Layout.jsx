import { useEffect, useState } from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { useLive } from "../hooks/live.jsx";
import { withToken } from "../lib/api.js";
import { setupDone, shouldOpenSetup } from "../lib/setup.js";
import Icon, { Logo } from "./Icon.jsx";

// A desktop-app frame: title bar on top, an icon rail on the left, a status bar at the bottom.
// Pages are grouped by what you're doing: watching, understanding, setting up.
export const NAV = [
  { group: "Watch", items: [
    { to: "/", label: "Overview", icon: "overview", end: true },
    { to: "/live", label: "Live", icon: "live" },
    { to: "/alerts", label: "Alerts", icon: "alerts", badge: true },
  ] },
  { group: "Understand", items: [
    { to: "/dogs", label: "Dogs", icon: "dogs" },
    { to: "/check", label: "Check", icon: "check", title: "Check a photo" },
    { to: "/activity", label: "Activity", icon: "activity" },
    { to: "/bites", label: "Bites", icon: "bites", title: "Bites data" },
  ] },
  { group: "Set up", items: [
    { to: "/cameras", label: "Cameras", icon: "cameras" },
    { to: "/settings", label: "Settings", icon: "settings" },
  ] },
];

const TITLES = {
  "/": "Overview", "/live": "Live", "/alerts": "Alerts", "/dogs": "Dogs", "/activity": "Activity",
  "/bites": "Bites data", "/check": "Check a photo", "/cameras": "Cameras", "/settings": "Settings", "/help": "Help",
};

export function pageTitle(pathname) {
  if (pathname.startsWith("/dogs/")) return "Dog profile";
  return TITLES[pathname] || "DogWatch";
}

function RailLink({ it, unseen, onNavigate }) {
  return (
    <NavLink to={it.to} end={it.end} className="nav-link" onClick={onNavigate} title={it.title || it.label}>
      <Icon name={it.icon} /><span className="nav-label">{it.title || it.label}</span><span className="rail-label">{it.label}</span>
      {it.badge && unseen > 0 ? <span className="badge" aria-label={`${unseen} new`}>{unseen > 99 ? "99+" : unseen}</span> : null}
    </NavLink>
  );
}

function Sidebar({ unseen, onNavigate }) {
  return (
    <nav className="sidebar" aria-label="Main">
      {NAV.map((g) => (
        <div className="nav-group" key={g.group} aria-label={g.group} role="group">
          {g.items.map((it) => <RailLink key={it.to} it={it} unseen={unseen} onNavigate={onNavigate} />)}
        </div>
      ))}
      <div className="sidebar-foot">
        <RailLink it={{ to: "/present", label: "Present", icon: "present", title: "Presentation view" }} onNavigate={onNavigate} />
        <RailLink it={{ to: "/help", label: "Help", icon: "help" }} onNavigate={onNavigate} />
        <a href={withToken("/console")} className="nav-link" title="Classic console">
          <Icon name="console" /><span className="nav-label">Classic console</span><span className="rail-label">Console</span>
        </a>
      </div>
    </nav>
  );
}

function TitleBar({ title, onMenu }) {
  const { unseen } = useLive();
  return (
    <header className="titlebar">
      <button className="btn quiet small menu-btn" onClick={onMenu} aria-label="Open menu"><Icon name="menu" /></button>
      <Link to="/" className="brand"><Logo /><b>DogWatch</b></Link>
      <span className="crumb-sep" aria-hidden="true">/</span>
      <h1>{title}</h1>
      <Link to="/alerts" className="bell" aria-label={unseen ? `Alerts, ${unseen} new` : "Alerts"} title="Alerts">
        <Icon name="alerts" />{unseen ? <span className="badge">{unseen > 99 ? "99+" : unseen}</span> : null}
      </Link>
    </header>
  );
}

function useClock() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(t);
  }, []);
  return now;
}

function StatusBar() {
  const { connected, sources, live } = useLive();
  const now = useClock();
  const list = sources || [];
  const running = list.filter((s) => (live[s.id]?.status || s.status) === "running").length;
  const dogs = Object.values(live).reduce((n, l) => n + (l.dogs?.length || 0), 0);
  const fps = Object.values(live).reduce((n, l) => n + (Number(l.inference_fps) || 0), 0);
  const conn = connected === null ? ["wait", "Connecting"] : connected ? ["ok", "Online"] : ["bad", "Offline"];
  return (
    <footer className="statusbar" role="status">
      <span><i className={`dot ${conn[0]}`} />{conn[1]}</span>
      <span title="Cameras watching">CAM <b>{sources ? `${running}/${list.length}` : "–"}</b></span>
      <span title="Dogs in view now">DOGS <b>{dogs}</b></span>
      <span title="Detections per second, all cameras">DET/S <b>{fps.toFixed(1)}</b></span>
      <span className="grow-sb" />
      <span className="sb-time">{now.toLocaleDateString(undefined, { day: "2-digit", month: "short", year: "numeric" })}</span>
      <span className="sb-time"><b>{now.toLocaleTimeString([], { hour12: false })}</b></span>
    </footer>
  );
}

function TabBar({ unseen, onMenu }) {
  const tabs = [NAV[0].items[0], NAV[0].items[1], NAV[0].items[2], NAV[1].items[0]];
  return (
    <nav className="tabbar" aria-label="Main pages">
      {tabs.map((it) => (
        <NavLink key={it.to} to={it.to} end={it.end}>
          <Icon name={it.icon} />{it.label}
          {it.badge && unseen > 0 ? <span className="badge">{unseen}</span> : null}
        </NavLink>
      ))}
      <button onClick={onMenu}><Icon name="menu" />More</button>
    </nav>
  );
}

export default function Layout() {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const { unseen, markAlertsSeen, sources, sourcesError, connected } = useLive();
  const [drawer, setDrawer] = useState(false);
  const [checked, setChecked] = useState(false);
  const title = pageTitle(pathname);

  useEffect(() => { document.title = title === "DogWatch" ? title : `${title} | DogWatch`; }, [title]);
  useEffect(() => { if (pathname === "/alerts") markAlertsSeen(); }, [pathname, markAlertsSeen]);
  // First visit with nothing connected: open the guided setup once.
  useEffect(() => {
    if (checked || !Array.isArray(sources) || sourcesError) return;
    setChecked(true);
    if (shouldOpenSetup({ sources, pathname, done: setupDone() })) navigate("/welcome", { replace: true });
  }, [checked, sources, sourcesError, pathname, navigate]);
  useEffect(() => {
    if (!drawer) return undefined;
    const esc = (e) => e.key === "Escape" && setDrawer(false);
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, [drawer]);

  return (
    <div className={`app${drawer ? " drawer-open" : ""}`}>
      <TitleBar title={title} onMenu={() => setDrawer(true)} />
      <Sidebar unseen={unseen} onNavigate={() => setDrawer(false)} />
      {drawer ? <div className="scrim" onClick={() => setDrawer(false)} /> : null}
      <div className="main">
        {sourcesError && connected === false ? (
          <p className="offline" role="alert"><b>Server not reachable.</b> Run start.bat again. Retrying…</p>
        ) : null}
        <main className="content" id="content"><Outlet /></main>
      </div>
      <StatusBar />
      <TabBar unseen={unseen} onMenu={() => setDrawer(true)} />
    </div>
  );
}
