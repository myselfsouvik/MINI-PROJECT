import { useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { pct } from "../lib/format.js";

// Drop in one photo: the detector finds the dogs, the image classifier says healthy / looks sick /
// not a dog for each. Nothing is stored.

const VERDICT = { healthy: "Looks healthy", sick: "Looks sick?", not_dog: "Not a dog", dog: "Dog" };
const CLASS_NAME = { healthy: "Healthy", sick: "Sick", not_dog: "Not a dog" };
const MAX_MB = 15;

export default function CheckPhoto() {
  const [file, setFile] = useState(null);
  const [url, setUrl] = useState(null);
  const [res, setRes] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => () => { if (url) URL.revokeObjectURL(url); }, [url]);

  const pick = async (f) => {
    if (!f) return;
    setRes(null); setError(null);
    if (f.size > MAX_MB * 1024 * 1024) { setError(`That photo is over ${MAX_MB} MB.`); return; }
    setFile(f); setUrl(URL.createObjectURL(f));
    setBusy(true);
    try {
      setRes(await api("/api/check-photo", {
        method: "POST", body: f, raw: true,
        headers: { "Content-Type": f.type || "application/octet-stream" },
      }));
    } catch (e) { setError(e.message); }
    setBusy(false);
  };

  const boxes = res ? res.dogs.filter((d) => !d.whole_photo) : [];

  return (
    <div className="check-page">
      <section className="sheet">
        <div className="sheet-head"><h2>Check a photo</h2></div>
        <p className="muted small">Pick a photo of a street dog. DogWatch finds the dogs in it, and the image classifier
          says how much each one looks like the sick dogs in its training photos. The photo is not saved.</p>
        <label className="drop"
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => { e.preventDefault(); pick(e.dataTransfer.files?.[0]); }}>
          <input type="file" accept="image/*" onChange={(e) => pick(e.target.files?.[0])} />
          <span>{file ? file.name : "Choose a photo or drop it here"}</span>
        </label>
        {busy ? <p className="small muted" role="status">Looking at the photo…</p> : null}
        {error ? <p className="error small" role="alert">{error}</p> : null}
      </section>

      {url && res ? (
        <div className="check-result">
          <section className="sheet">
            <div className="check-pic">
              <img src={url} alt="The photo you chose" />
              {boxes.map((d, i) => {
                const [x1, y1, x2, y2] = d.box;
                return (
                  <span key={i} className={`check-box ${d.verdict}`} style={{
                    left: `${(x1 / res.width) * 100}%`, top: `${(y1 / res.height) * 100}%`,
                    width: `${((x2 - x1) / res.width) * 100}%`, height: `${((y2 - y1) / res.height) * 100}%`,
                  }}><b>{i + 1}</b></span>
                );
              })}
            </div>
          </section>
          <section className="sheet">
            <div className="sheet-head">
              <h2>{boxes.length ? `Found ${boxes.length === 1 ? "1 dog" : `${boxes.length} dogs`}` : "No dog found"}</h2>
            </div>
            {!boxes.length && res.dogs[0]?.whole_photo
              ? <p className="small muted">The detector saw no dog, so the classifier looked at the whole photo.</p> : null}
            {!res.classifier ? <p className="small muted">No image classifier is loaded, so only the detector ran.</p> : null}
            <ol className="check-list">
              {res.dogs.map((d, i) => (
                <li key={i}>
                  <p><b>{d.whole_photo ? "Whole photo" : `Dog ${i + 1}`}</b>{" "}
                    <span className={`verdict ${d.verdict}`}>{VERDICT[d.verdict]}</span>
                    {d.looks_like ? <span className="small muted"> (the detector also saw a {d.looks_like} here)</span> : null}
                    {d.detector_confidence ? <span className="small muted"> · detector {pct(d.detector_confidence)}</span> : null}</p>
                  {Object.keys(d.probabilities).length ? (
                    <ul className="bars">
                      {Object.entries(d.probabilities).map(([k, v]) => (
                        <li key={k}><span>{CLASS_NAME[k] || k}</span>
                          <span className="bar"><i className={k} style={{ width: pct(v) }} /></span>
                          <span className="num">{pct(v)}</span></li>
                      ))}
                    </ul>
                  ) : null}
                </li>
              ))}
            </ol>
            {res.other_animals.length
              ? <p className="small muted">Other animals: {res.other_animals.map((o) => `${o.name} (${pct(o.confidence)})`).join(", ")}.</p> : null}
            <p className="small muted">{res.note}</p>
          </section>
        </div>
      ) : null}
    </div>
  );
}
