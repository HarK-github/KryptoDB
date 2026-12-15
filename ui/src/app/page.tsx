"use client"

import { useEffect, useState } from "react"
import { ArrowDownRight, ArrowUpRight, Asterisk, Database, GitBranch, LockKeyhole, Network, ShieldCheck } from "lucide-react"
import EarthGraph from "@/components/earth-graph"
import "./landing.css"

const githubUrl = "https://github.com/HarK-github/KryptoDB"
const demoVideoUrl = "https://github.com/user-attachments/assets/6dc7dd7b-9795-4dc6-a76c-4cd5302b3ec6"
const videoOnly = process.env.DEMO_VIDEO_ONLY === "1"
const ctaHref = videoOnly ? "#demo" : "/playground"

function Mark() {
  return <span className="brand-mark" aria-hidden="true"><Network size={18} strokeWidth={1.7} /></span>
}

const projects = [
  { number: "01", title: "Memory with provenance", detail: "Every answer traces back to the facts and relationships that support it.", tag: "RETRIEVAL", art: "project-art--graph", icon: GitBranch },
  { number: "02", title: "Access by design", detail: "Scope-aware reads and writes keep each agent inside its intended boundary.", tag: "SECURITY", art: "project-art--access", icon: LockKeyhole },
  { number: "03", title: "Knowledge that changes", detail: "Contradictions, validity windows, and attributed facts are part of the model.", tag: "MEMORY", art: "project-art--memory", icon: Database },
]

function Ticker() {
  return <div className="ticker" aria-label="Graph memory infrastructure"><div className="ticker-track" aria-hidden="true">
    {[0, 1].map((copy) => <div className="ticker-run" key={copy}><span>MEMORY, MADE</span><Asterisk /><em>traceable</em><Asterisk /><span className="ticker-outline">BY DESIGN</span><Asterisk /><em>built for agents</em><Asterisk /></div>)}
  </div></div>
}

export default function KryptoDBLanding() {
  const [menuOpen, setMenuOpen] = useState(false)
  useEffect(() => { const close = (e: KeyboardEvent) => e.key === "Escape" && setMenuOpen(false); document.addEventListener("keydown", close); return () => document.removeEventListener("keydown", close) }, [])
  const closeMenu = () => setMenuOpen(false)

  return <div className="landing-page" id="top">
    <div className="structural-grid" aria-hidden="true" />
    <div className={`menu-backdrop ${menuOpen ? "open" : ""}`} onClick={closeMenu} />
    <header className="landing-header">
      <nav className={`landing-nav ${menuOpen ? "open" : ""}`} aria-label="Main navigation">
        <a href="#work" onClick={closeMenu}>Capabilities</a><a href="#approach" onClick={closeMenu}>Approach</a><a href="#journal" onClick={closeMenu}>Journal</a>
      </nav>
      <a className="logo" href="#top" aria-label="KryptoDB home"><Mark /><span className="logo-name"><em>Krypto</em><strong>DB</strong></span></a>
      <a className="header-cta" href={ctaHref}>{videoOnly ? "Watch demo" : "Open playground"} <ArrowUpRight size={14} /></a>
      <button className={`burger ${menuOpen ? "open" : ""}`} aria-label="Toggle navigation" aria-expanded={menuOpen} onClick={() => setMenuOpen(!menuOpen)}><i/><i/></button>
    </header>

    <main>
      <section className="hero" aria-labelledby="hero-title">
        <div className="hero-copy">
          <div className="availability"><span className="status-pulse" /> GRAPH MEMORY / SYSTEM 01</div>
          <h1 id="hero-title"><span>Memory for</span><span className="hero-second"><i>agents.</i> <b>Grounded</b></span><span className="hero-third">in graph truth.</span></h1>
          <div className="hero-bottom">
            <p className="lede">A durable memory layer for multi-agent systems. Retrieve across connected facts, inspect every source, and keep context within its boundaries.</p>
            <div className="hero-actions"><a className="start-button" href={ctaHref}>{videoOnly ? "Watch the demo" : "Enter the playground"} <ArrowUpRight size={17} /></a><a className="text-link" href={githubUrl} target="_blank" rel="noreferrer">Explore the repository <ArrowUpRight size={14} /></a></div>
          </div>
          <div className="hero-readout"><span>01 — HYBRID RETRIEVAL</span><span>02 — ATTRIBUTED FACTS</span><span>03 — NEO4J GRAPH</span></div>
        </div>
        <div className="hero-visual" aria-label="Interactive graph of connected memory nodes">
          <div className="visual-topline"><span>FIG. 01 / LIVE GRAPH MODEL</span><span>37° 46′ 49.2″ N</span></div>
          <div className="earth-frame"><div className="hero-earth"><EarthGraph /></div><div className="graph-crosshair" aria-hidden="true" /></div>
          <div className="system-card"><div className="system-card-head"><span>MEMORY FABRIC</span><span className="system-live"><i /> ACTIVE</span></div><div className="system-id">KDB / GRAPH–001</div><div className="system-bars"><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/><i/></div><div className="system-card-foot"><span>VECTOR + FULLTEXT</span><span>2-HOP SEARCH</span></div></div>
          <div className="visual-caption"><span>CONNECTED CONTEXT, WITH SOURCE.</span><span>SCROLL TO EXPLORE <ArrowDownRight size={13}/></span></div>
        </div>
      </section>

      <Ticker />

      {videoOnly && <section className="demo-section" id="demo">
        <div className="section-heading"><div><span className="eyebrow">RECORDED DEMO / 2 MIN</span><h2>See it <i>remember.</i></h2></div><p>A walkthrough of an earlier version of the agent and its memory graph. To run the current one, follow the <a href={githubUrl} target="_blank" rel="noreferrer">setup guide on GitHub</a>.</p></div>
        <video src={demoVideoUrl} controls playsInline preload="metadata" aria-label="KryptoDB demo video" />
      </section>}

      <section className="work-section" id="work">
        <div className="section-heading"><div><span className="eyebrow">THE SYSTEM / 01—03</span><h2>Infrastructure for <i>remembering.</i></h2></div><p>Useful context should be retrievable, inspectable, and governed at every step.</p></div>
        <div className="project-list">{projects.map(({ number, title, detail, tag, art, icon: Icon }) => <a className="project-row" href={ctaHref} key={number}>
          <span className="project-number">{number}</span><div className="project-title"><h3>{title}</h3><p>{detail}</p></div>
          <div className={`project-art ${art}`} aria-hidden="true"><div className="art-grid"/><Icon size={46} strokeWidth={1} /><span>{tag} / KDB</span></div>
          <span className="project-tag">{tag}</span><span className="project-view"><ArrowUpRight size={17}/></span>
        </a>)}</div>
      </section>

      <section className="approach-section" id="approach">
        <div className="approach-kicker"><span className="eyebrow">A DIFFERENT KIND OF CONTEXT</span><span>DESIGNED FOR SYSTEMS THAT NEED TO KNOW WHY.</span></div>
        <div className="approach-statement"><span>Not another</span><span>black box.</span><span className="approach-em">A memory with</span><span className="approach-em">a <i>paper trail.</i></span></div>
        <div className="approach-bottom"><p>KryptoDB connects vector and full-text search to a traversable knowledge graph. Each result carries its provenance. Each operation respects scope.</p><a href={ctaHref} className="round-link" aria-label={videoOnly ? "Watch the demo" : "Explore the playground"}><ArrowUpRight size={21}/></a></div>
        <div className="approach-index"><span><ShieldCheck size={15}/> ACCESS CONTROL AT THE EDGE</span><span>01 / STORE</span><span>02 / RETRIEVE</span><span>03 / VERIFY</span></div>
      </section>

      <section className="journal-section" id="journal">
        <div className="journal-title"><span className="eyebrow">FIELD NOTES / 001</span><h2>Built to make<br/><i>context accountable.</i></h2></div>
        <div className="journal-note"><div className="note-rule"/><p>When an agent remembers, the system should be able to show what it remembers, where it came from, and who is allowed to see it.</p><div className="note-meta"><span>DESIGN PRINCIPLE</span><span>READ / 04 MIN</span></div></div>
      </section>
    </main>

    <footer className="landing-footer">
      <div className="footer-top"><span className="eyebrow">HAVE A SYSTEM THAT NEEDS A MEMORY?</span><a href="mailto:hello@kryptodb.dev">Let’s build <i>with context.</i><ArrowUpRight size={26}/></a><div className="footer-cta-row"><a href={ctaHref} className="start-button start-button-light">{videoOnly ? "Watch the demo" : "Open the playground"} <ArrowUpRight size={16}/></a><a href={githubUrl} target="_blank" rel="noreferrer" className="footer-github">VIEW SOURCE ON GITHUB <ArrowUpRight size={13}/></a></div></div>
      <div className="footer-watermark" aria-hidden="true">KRYPTODB</div>
      <div className="footer-bottom"><a className="footer-brand" href="#top"><Mark/><span><i>Krypto</i>DB</span></a><span className="footer-status"><i/> SYSTEM INTERFACE READY</span><span>© 2026 KRYPTODB / GRAPH MEMORY INFRASTRUCTURE</span><a href="#top">BACK TO TOP ↑</a></div>
    </footer>
  </div>
}
