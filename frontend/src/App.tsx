import { useEffect, useRef, useState } from 'react'
import './App.css'

const WS_URL = 'ws://127.0.0.1:8765'

type Speaker = 'them' | 'you'

interface Line {
  id: number
  speaker: Speaker
  text: string
  translation?: string
  translating?: boolean
}

interface SuggestionItem {
  en: string
  es?: string
}

function App() {
  const [theme, setTheme] = useState<'dark' | 'light'>(() => {
    return (localStorage.getItem('ea_theme') as 'dark' | 'light') || 'dark'
  })
  const [connected, setConnected] = useState(false)
  const [lines, setLines] = useState<Line[]>([])
  const [partialThem, setPartialThem] = useState('')
  const [partialYou, setPartialYou] = useState('')
  const [vadYou, setVadYou] = useState(false)
  const [vadThem, setVadThem] = useState(false)
  const [playingIdx, setPlayingIdx] = useState<number | null>(null)
  const [suggestions, setSuggestions] = useState<SuggestionItem[]>([])
  const [customText, setCustomText] = useState('')
  const [activeQuery, setActiveQuery] = useState('')
  const [loadingCustom, setLoadingCustom] = useState(false)
  const [customError, setCustomError] = useState<string | null>(null)
  const [contextItems, setContextItems] = useState<string[]>([])
  const [contextInput, setContextInput] = useState('')

  const idCounter = useRef(0)
  const feedEndRef = useRef<HTMLDivElement>(null)
  const socketRef = useRef<WebSocket | null>(null)
  const customTimeoutRef = useRef<number | null>(null)

  useEffect(() => {
    localStorage.setItem('ea_theme', theme)
  }, [theme])

  useEffect(() => {
    let retryTimer: number
    let cancelled = false

    function connect() {
      if (cancelled) return
      try {
        const socket = new WebSocket(WS_URL)
        socketRef.current = socket

        socket.onopen = () => {
          if (cancelled) return
          setConnected(true)
        }

        socket.onclose = () => {
          if (cancelled) return
          setConnected(false)
          setVadYou(false)
          setVadThem(false)
          setLoadingCustom(false)
          retryTimer = window.setTimeout(connect, 1000)
        }

        socket.onerror = () => {
          // Let onclose handle reconnect
        }

        socket.onmessage = (event) => {
          if (cancelled) return
          try {
            const msg = JSON.parse(event.data)
            const speaker: Speaker = msg.speaker === 'you' ? 'you' : 'them'

            if (msg.type === 'vad') {
              if (speaker === 'you') setVadYou(Boolean(msg.active))
              else setVadThem(Boolean(msg.active))
            } else if (msg.type === 'partial') {
              if (speaker === 'you') setPartialYou(msg.text)
              else setPartialThem(msg.text)
            } else if (msg.type === 'final') {
              if (speaker === 'you') {
                setPartialYou('')
                setVadYou(false)
              } else {
                setPartialThem('')
                setVadThem(false)
              }
              const msgId = typeof msg.id === 'number' ? msg.id : ++idCounter.current
              setLines((prev) =>
                [
                  ...prev,
                  {
                    id: msgId,
                    speaker,
                    text: msg.text,
                    translation: msg.translation || '',
                    translating: speaker === 'them',
                  },
                ].slice(-80)
              )
            } else if (msg.type === 'message_translation') {
              const msgId = msg.id
              const translation = msg.translation || ''
              setLines((prev) =>
                prev.map((line) => {
                  if (
                    line.id === msgId ||
                    (line.speaker === 'them' && line.text === msg.text && !line.translation)
                  ) {
                    return {
                      ...line,
                      translation: translation || line.translation,
                      translating: false,
                    }
                  }
                  return line
                })
              )
            } else if (msg.type === 'suggestions') {
              if (customTimeoutRef.current) {
                window.clearTimeout(customTimeoutRef.current)
                customTimeoutRef.current = null
              }
              // If this is an automatic background suggestion (no msg.query),
              // don't overwrite if the user is waiting for or viewing custom query options
              if (!msg.query && (loadingCustom || activeQuery)) {
                return
              }
              const rawOptions: any[] = msg.options ?? []
              const formatted: SuggestionItem[] = rawOptions.map((opt) => {
                if (typeof opt === 'string') return { en: opt, es: '' }
                return { en: opt.en || '', es: opt.es || '' }
              })
              setSuggestions(formatted)
              setLoadingCustom(false)
              setCustomError(null)
              if (msg.query) {
                setActiveQuery(msg.query)
              }
            } else if (msg.type === 'suggestions_translations') {
              const translations: string[] = msg.translations ?? []
              const englishOpts: string[] = msg.english_options ?? []
              setSuggestions((prev) => {
                if (englishOpts.length > 0) {
                  const match =
                    prev.length === englishOpts.length &&
                    prev.every((item, idx) => item.en === englishOpts[idx])
                  if (!match) return prev
                }
                return prev.map((item, idx) => ({
                  ...item,
                  es: translations[idx] || item.es || '',
                }))
              })
            } else if (msg.type === 'context_update') {
              setContextItems(msg.items ?? [])
            } else if (msg.type === 'suggestions_error') {
              if (customTimeoutRef.current) {
                window.clearTimeout(customTimeoutRef.current)
                customTimeoutRef.current = null
              }
              setLoadingCustom(false)
              setActiveQuery('')
              setCustomError(msg.error || 'No se pudo obtener la traducción. Intenta de nuevo.')
            }
          } catch {
            // ignore malformed frame
          }
        }
      } catch {
        retryTimer = window.setTimeout(connect, 1000)
      }
    }

    connect()
    return () => {
      cancelled = true
      window.clearTimeout(retryTimer)
      if (customTimeoutRef.current) window.clearTimeout(customTimeoutRef.current)
      if (socketRef.current) socketRef.current.close()
    }
  }, [activeQuery, loadingCustom])

  useEffect(() => {
    feedEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [lines, partialThem, partialYou])

  // Clicking the card plays the pronunciation and mutes monitor
  const handleCardClick = (text: string, idx: number) => {
    if ('speechSynthesis' in window) {
      window.speechSynthesis.cancel()

      // Notify backend to mute incoming monitor capture so it doesn't transcribe itself
      if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
        socketRef.current.send(JSON.stringify({ type: 'tts_status', active: true }))
      }

      const utterance = new SpeechSynthesisUtterance(text)
      utterance.lang = 'en-US'
      utterance.rate = 0.9 // Pacing suited for language learners
      setPlayingIdx(idx)

      const onFinish = () => {
        setPlayingIdx(null)
        if (socketRef.current && socketRef.current.readyState === WebSocket.OPEN) {
          socketRef.current.send(JSON.stringify({ type: 'tts_status', active: false }))
        }
      }

      utterance.onend = onFinish
      utterance.onerror = onFinish
      window.speechSynthesis.speak(utterance)
    }
  }

  const handleSendCustom = (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    const trimmed = customText.trim()
    if (!trimmed || !socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) return

    setLoadingCustom(true)
    setCustomError(null)
    setActiveQuery(trimmed)

    if (customTimeoutRef.current) {
      window.clearTimeout(customTimeoutRef.current)
    }
    // Safety fallback: if backend takes >25s, unlock UI and show error
    customTimeoutRef.current = window.setTimeout(() => {
      setLoadingCustom(false)
      setActiveQuery('')
      setCustomError('La traducción tardó demasiado tiempo. Intenta de nuevo.')
    }, 25000)

    socketRef.current.send(JSON.stringify({ type: 'custom_intent', text: trimmed }))
    setCustomText('')
  }

  const handleAddContext = (e?: React.FormEvent) => {
    if (e) e.preventDefault()
    const trimmed = contextInput.trim()
    if (!trimmed || !socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) return
    socketRef.current.send(JSON.stringify({ type: 'add_context', text: trimmed }))
    setContextInput('')
  }

  const handleAddQuickTag = (tagText: string) => {
    if (!socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) return
    socketRef.current.send(JSON.stringify({ type: 'add_context', text: tagText }))
  }

  const handleRemoveContext = (idx: number) => {
    if (!socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) return
    socketRef.current.send(JSON.stringify({ type: 'remove_context', index: idx }))
  }

  const handleClearContext = () => {
    if (!socketRef.current || socketRef.current.readyState !== WebSocket.OPEN) return
    socketRef.current.send(JSON.stringify({ type: 'clear_context' }))
  }

  const showEmpty = lines.length === 0 && !partialThem && !partialYou

  return (
    <div className="app-container" data-theme={theme}>
      {/* =========================================================================
          LEFT 3/4 PANEL: CONVERSATION & ASSISTANT CO-PILOT
         ========================================================================= */}
      <div className="main-section">
        {/* Toolbar */}
        <header className="ea-toolbar">
          <div className="brand-group">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="var(--ea-blue)" strokeWidth="1.7" strokeLinecap="round">
              <circle cx="12" cy="12" r="9.2" strokeOpacity="0.35" />
              <path d="M7.4 12v0.1" />
              <path d="M9.7 9.4v5.2" />
              <path d="M12 7.3v9.4" />
              <path d="M14.3 9.9v4.2" />
              <path d="M16.6 11.4v1.2" />
            </svg>
            <span className="brand-title">English Assist</span>
          </div>

          <div className="vad-group">
            <div className={`vad-pill you ${vadYou ? 'active' : ''}`}>
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="var(--ea-blue)" strokeWidth="2" strokeLinecap="round">
                <rect x="9" y="2.5" width="6" height="11" rx="3" />
                <path d="M5.5 11a6.5 6.5 0 0 0 13 0" />
                <path d="M12 17.5V21" />
              </svg>
              <span>You</span>
            </div>
            <div className={`vad-pill call ${vadThem ? 'active' : ''}`}>
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="var(--ea-green)" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M4 9.5v5h3.2L12 18.5v-13L7.2 9.5H4z" />
                <path d="M15.8 9.2a4 4 0 0 1 0 5.6" />
                <path d="M18.6 6.6a8 8 0 0 1 0 10.8" />
              </svg>
              <span>Call</span>
            </div>
          </div>

          <div className="toolbar-spacer" />

          {/* Connection Status */}
          <div className="status-chip">
            <span className={`status-dot ${connected ? '' : 'offline'}`} />
            <span className="status-text">{connected ? 'Connected' : 'Reconnecting…'}</span>
          </div>

          {/* Theme Segmented Switcher */}
          <div className="segmented-control">
            <button
              type="button"
              className={`segment-btn ${theme === 'light' ? 'active' : ''}`}
              onClick={() => setTheme('light')}
              title="Light Mode"
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round">
                <circle cx="12" cy="12" r="4.2" />
                <path d="M12 2.6v2.2M12 19.2v2.2M2.6 12h2.2M19.2 12h2.2M5.4 5.4l1.6 1.6M17 17l1.6 1.6M18.6 5.4L17 7M7 17l-1.6 1.6" />
              </svg>
            </button>
            <button
              type="button"
              className={`segment-btn ${theme === 'dark' ? 'active' : ''}`}
              onClick={() => setTheme('dark')}
              title="Dark Mode"
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round">
                <path d="M20 14.2A8.4 8.4 0 0 1 9.8 4a8.4 8.4 0 1 0 10.2 10.2z" />
              </svg>
            </button>
          </div>
        </header>

        {/* Conversation Timeline */}
        <main className="ea-timeline">
          {showEmpty && <p className="timeline-empty">Waiting for the conversation to start…</p>}
          {lines.map((line) => (
            <div key={line.id} className={`bubble-row ${line.speaker}`}>
              <div className={`ea-bubble ${line.speaker}`}>
                <div className="bubble-en">{line.text}</div>
                {line.speaker === 'them' && (
                  line.translation ? (
                    <>
                      <div className="bubble-divider" />
                      <div className="bubble-es">
                        <span>{line.translation}</span>
                      </div>
                    </>
                  ) : line.translating ? (
                    <>
                      <div className="bubble-divider" />
                      <div className="bubble-es loading">
                        <span>traduciendo al español…</span>
                      </div>
                    </>
                  ) : null
                )}
              </div>
            </div>
          ))}
          {partialThem && (
            <div className="bubble-row them">
              <div className="ea-bubble them partial">
                <div className="bubble-en">{partialThem}</div>
              </div>
            </div>
          )}
          {partialYou && (
            <div className="bubble-row you">
              <div className="ea-bubble you partial">
                <div className="bubble-en">{partialYou}</div>
              </div>
            </div>
          )}
          <div ref={feedEndRef} />
        </main>

        {/* Bottom Shelf (Assistant Controls) */}
        <section className="ea-shelf">
          {activeQuery && (
            <div className="active-query-badge">
              <span className="active-query-text">Para: “{activeQuery}”</span>
              <button
                type="button"
                className="clear-query-btn"
                onClick={() => {
                  setActiveQuery('')
                  setCustomError(null)
                }}
                title="Volver a sugerencias automáticas"
              >
                ✕
              </button>
            </div>
          )}

          {customError && (
            <div className="shelf-error-banner">
              <span>⚠️ {customError}</span>
              <button type="button" onClick={() => setCustomError(null)}>
                ✕
              </button>
            </div>
          )}

          {/* Quick Query Form */}
          <form className="intent-row" onSubmit={handleSendCustom}>
            <div className="intent-input-box">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="var(--ea-text3)" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                <path d="M12 3.2a5.8 5.8 0 0 0-3.4 10.5c.6.5.9 1.1.9 1.8v.3h5v-.3c0-.7.3-1.3.9-1.8A5.8 5.8 0 0 0 12 3.2z" />
                <path d="M10 19.2h4M10.6 21.2h2.8" />
              </svg>
              <input
                type="text"
                value={customText}
                onChange={(e) => setCustomText(e.target.value)}
                placeholder="¿Qué quieres decir? (ej: de qué equipo sos / gano 1000 usd pero…)"
              />
            </div>
            <button
              type="submit"
              className="intent-btn"
              disabled={loadingCustom || !customText.trim() || !connected}
            >
              {loadingCustom ? 'Traduciendo…' : (
                <>
                  ¿Cómo lo digo? <span style={{ opacity: 0.7, fontSize: 12 }}>↵</span>
                </>
              )}
            </button>
          </form>

          {/* 3 Suggestion Cards */}
          <div className="cards-grid">
            {loadingCustom ? (
              <div className="cards-loading-pulse">
                ⚡ Pensando cómo decir &ldquo;{activeQuery}&rdquo; de forma natural…
              </div>
            ) : suggestions.length === 0 ? (
              <div className="cards-empty">
                esperando silencio para sugerir respuestas o escribe arriba lo que quieras decir…
              </div>
            ) : (
              suggestions.map((item, i) => (
                <button
                  type="button"
                  key={i}
                  className="ea-card"
                  onClick={() => handleCardClick(item.en, i)}
                  title="Haz clic para escuchar la pronunciación en inglés"
                >
                  {playingIdx === i && <span className="card-glow-overlay" />}
                  <div className="card-en">“{item.en}”</div>
                  <div className="card-divider" />
                  <div className={`card-es ${item.es ? '' : 'loading'}`}>
                    <span>{item.es || 'traduciendo al español…'}</span>
                  </div>
                </button>
              ))
            )}
          </div>
        </section>
      </div>

      {/* =========================================================================
          RIGHT 1/4 PANEL: DYNAMIC LIVE CONTEXT SIDEBAR
         ========================================================================= */}
      <aside className="context-sidebar">
        <div className="sidebar-header">
          <div className="sidebar-title-row">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="var(--ea-blue)" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
              <path d="M15.5 3.5a4.2 4.2 0 0 0-4.2 4.2v12.8h3.4v-3.6h1.6a4.2 4.2 0 0 0 0-8.4" />
              <path d="M11.3 7.7A4.2 4.2 0 0 0 5 11.4a4.2 4.2 0 0 0 1.6 3.3" />
            </svg>
            <span className="sidebar-title-text">Contexto en vivo</span>
            <span className="sidebar-count-badge">{contextItems.length}</span>
            <div style={{ flex: 1 }} />
            {contextItems.length > 0 && (
              <button
                type="button"
                className="clear-btn"
                onClick={handleClearContext}
                title="Limpiar todas las notas de contexto"
              >
                Limpiar
              </button>
            )}
          </div>
          <p className="sidebar-description">
            Alimenta detalles de la llamada en tiempo real (empresa, país del cliente, gustos, temas) para afinar las respuestas.
          </p>
        </div>

        {/* Active Context Notes List */}
        <div className="sidebar-content">
          {contextItems.length > 0 ? (
            <div className="notes-stack">
              {contextItems.map((item, idx) => (
                <div key={idx} className="note-item">
                  <span className="note-accent-bar" />
                  <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="var(--ea-blue)" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" style={{ marginTop: 2, flex: '0 0 auto' }}>
                    <path d="M9 4h6l-1 5.2 3 3.3v1.5H7v-1.5l3-3.3z" />
                    <path d="M12 14v6" />
                  </svg>
                  <span className="note-text-content">{item}</span>
                  <button
                    type="button"
                    className="note-remove-btn"
                    onClick={() => handleRemoveContext(idx)}
                    title="Eliminar este punto"
                  >
                    ✕
                  </button>
                </div>
              ))}
            </div>
          ) : (
            <div className="sidebar-empty-state">
              <svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="var(--ea-text3)" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
                <path d="M14 3H6.6A1.6 1.6 0 0 0 5 4.6v14.8A1.6 1.6 0 0 0 6.6 21h8.8a1.6 1.6 0 0 0 1.6-1.6V9z" />
                <path d="M14 3v6h5" />
                <path d="M9 13h4M9 16.5h3" />
              </svg>
              <p className="empty-main-text">Sin contexto adicional aún.</p>
              <p className="empty-sub-text">Escribe notas o usa una sugerencia:</p>
              <div className="chips-list">
                {[
                  'Entrevista laboral en EE.UU.',
                  'Charla informal tech',
                  'Cliente angloparlante de Asia'
                ].map((chipText, cIdx) => (
                  <button
                    key={cIdx}
                    type="button"
                    className="chip-btn"
                    onClick={() => handleAddQuickTag(chipText)}
                  >
                    + {chipText}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* Docked Input at Bottom of Sidebar */}
        <form className="sidebar-dock" onSubmit={handleAddContext}>
          <div className="dock-input-box">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="var(--ea-text3)" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <path d="M16.5 3.6l3.9 3.9L8.9 19H5v-3.9z" />
              <path d="M13.8 6.3l3.9 3.9" />
            </svg>
            <input
              type="text"
              value={contextInput}
              onChange={(e) => setContextInput(e.target.value)}
              placeholder="Ej: le gusta BTS / cliente chino / puesto senior…"
            />
          </div>
          <button
            type="submit"
            className="dock-add-btn"
            disabled={!contextInput.trim() || !connected}
          >
            + Agregar contexto ↵
          </button>
        </form>
      </aside>
    </div>
  )
}

export default App
