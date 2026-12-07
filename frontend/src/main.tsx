import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import "./index.css";
import { registerAppWorker } from "./appWorker";
import { initializeTheme } from "./theme";

initializeTheme();
// iOS Safari applies :active pressed styles only when a touch listener exists.
document.addEventListener("touchstart", () => {}, { passive: true });
void registerAppWorker().catch(() => {});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
