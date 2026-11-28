import React from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
// System fonts (Segoe UI, Cascadia Mono on Windows): native desktop look, nothing to download.
import "./tokens.css";
import "./app.css";
import App from "./App.jsx";
import { LiveProvider } from "./hooks/live.jsx";

createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <BrowserRouter>
      <LiveProvider>
        <App />
      </LiveProvider>
    </BrowserRouter>
  </React.StrictMode>,
);
