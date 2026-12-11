import React, { useState } from "react";
import { readSiteKey } from "./apiClient.js";

export default function App() {
  const [statusMessage, setStatusMessage] = useState("Ready");
  const hasKey = Boolean(readSiteKey());

  function handleCheck(event) {
    event.preventDefault();
    setStatusMessage(hasKey ? "Site key detected" : "Ready (proxy-authenticated)");
  }

  return (
    <div className="app-shell">
      <header className="app-header">
        <div className="container header-inner">
          <h1 className="app-title">Simulated Web App</h1>
          <nav className="app-nav" aria-label="Primary">
            <a href="/" className="nav-link">
              Home
            </a>
            <a href="/workspace" className="nav-link">
              Workspace
            </a>
          </nav>
        </div>
      </header>
      <main className="container app-main">
        <section className="card">
          <h2>Starter Workspace</h2>
          <p className="muted">
            Replace this starter view with the domain UI backed by declared route aliases.
          </p>
          <form className="inline-form" onSubmit={handleCheck}>
            <button type="submit" className="btn btn-primary">
              Check status
            </button>
            <span className="status-text" role="status">
              {statusMessage}
            </span>
          </form>
        </section>
      </main>
    </div>
  );
}
