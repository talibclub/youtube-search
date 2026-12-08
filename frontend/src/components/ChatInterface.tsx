import React, { useState, useRef, useEffect } from 'react';

const API_BASE = import.meta.env.VITE_API_URL ||
  (typeof window !== "undefined" && (window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1")
    ? "http://localhost:5000"
    : "");

interface Video {
  id: string;
  title: string;
  published_at: string;
  thumbnail: string;
}

interface Message {
  role: 'user' | 'assistant' | 'system';
  content: string;
  context?: any[];
}

interface ChatSession {
  id: string;
  title: string;
  messages: Message[];
  updatedAt: number;
}

interface ChatInterfaceProps {
  videos?: Video[];
}

const STARTER_PROMPTS = [
  "ความสำคัญของการละหมาดในอิสลามคืออะไร?",
  "วิธีอาบน้ำละหมาดที่ถูกต้องตามซุนนะฮ์",
  "ดุอาอ์ที่แนะนำเมื่อรู้สึกทุกข์ใจหรือกังวล",
];

export function ChatInterface({ videos = [] }: ChatInterfaceProps) {
  const [sessions, setSessions] = useState<ChatSession[]>(() => {
    if (typeof window !== "undefined") {
      const saved = localStorage.getItem("chat_sessions");
      if (saved) {
        try {
          const parsed = JSON.parse(saved);
          if (Array.isArray(parsed) && parsed.length > 0) return parsed;
        } catch {
          // ignore invalid cache
        }
      }
    }
    return [{
      id: Date.now().toString(),
      title: "แชทใหม่",
      messages: [],
      updatedAt: Date.now()
    }];
  });

  const [activeSessionId, setActiveSessionId] = useState<string>(sessions[0]?.id);
  const activeSession = sessions.find(s => s.id === activeSessionId) || sessions[0];
  const messages = activeSession ? activeSession.messages : [];

  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [isMobile, setIsMobile] = useState(typeof window !== "undefined" ? window.innerWidth <= 768 : false);
  const [isSidebarOpen, setIsSidebarOpen] = useState(typeof window !== "undefined" ? window.innerWidth > 768 : true);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const handleResize = () => {
      const mobile = window.innerWidth <= 768;
      setIsMobile(mobile);
      setIsSidebarOpen(!mobile);
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  useEffect(() => {
    if (typeof window !== "undefined") {
      localStorage.setItem("chat_sessions", JSON.stringify(sessions));
    }
  }, [sessions]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages]);

  const updateActiveSession = (newMessages: Message[], autoTitle?: string) => {
    setSessions(prev => prev.map(s => {
      if (s.id === activeSessionId) {
        return {
          ...s,
          messages: newMessages,
          title: autoTitle || s.title,
          updatedAt: Date.now()
        };
      }
      return s;
    }).sort((a, b) => b.updatedAt - a.updatedAt));
  };

  const createNewSession = () => {
    const newSession: ChatSession = {
      id: Date.now().toString(),
      title: "แชทใหม่",
      messages: [],
      updatedAt: Date.now()
    };
    setSessions(prev => [newSession, ...prev]);
    setActiveSessionId(newSession.id);
    if (isMobile) setIsSidebarOpen(false);
  };

  const deleteSession = (e: React.MouseEvent, id: string) => {
    e.stopPropagation();
    if (!confirm("ต้องการลบห้องแชทนี้หรือไม่?")) return;
    setSessions(prev => {
      const filtered = prev.filter(s => s.id !== id);
      if (filtered.length === 0) {
        const fresh: ChatSession = {
          id: Date.now().toString(),
          title: "แชทใหม่",
          messages: [],
          updatedAt: Date.now()
        };
        setActiveSessionId(fresh.id);
        return [fresh];
      }
      if (activeSessionId === id) {
        setActiveSessionId(filtered[0].id);
      }
      return filtered;
    });
  };

  const sendMessage = async (textToSend: string) => {
    const trimmed = textToSend.trim();
    if (!trimmed || loading) return;

    const userMessage: Message = { role: 'user', content: trimmed };
    const currentMessages: Message[] = [...messages, userMessage];

    let newTitle = activeSession.title;
    if (activeSession.title === "แชทใหม่" && currentMessages.filter(m => m.role === 'user').length === 1) {
      newTitle = trimmed.substring(0, 32) + (trimmed.length > 32 ? "..." : "");
    }

    updateActiveSession(currentMessages, newTitle);
    setInput('');
    setLoading(true);

    const msgsWithLoading: Message[] = [...currentMessages, { role: 'assistant', content: '⏳ กำลังเชื่อมต่อผู้ช่วย AI...' }];
    updateActiveSession(msgsWithLoading, newTitle);

    try {
      const messageHistory = currentMessages.map(m => ({ role: m.role, content: m.content }));

      const response = await fetch(`${API_BASE}/api/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          messages: messageHistory
        })
      });

      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        throw new Error(errorData.error || "เกิดข้อผิดพลาดในการเชื่อมต่อกับ AI");
      }

      if (!response.body) throw new Error("ไม่ได้รับข้อมูลตอบกลับจากเซิร์ฟเวอร์");

      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let done = false;
      let assistantText = "";
      let buffer = "";
      const finalMsgs = msgsWithLoading.map(msg => ({ ...msg }));

      while (!done) {
        const { value, done: readerDone } = await reader.read();
        done = readerDone;
        if (value) {
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split('\n');
          buffer = lines.pop() || "";

          for (const line of lines) {
            const trimmedLine = line.trim();
            if (trimmedLine.startsWith('data: ')) {
              const dataStr = trimmedLine.slice(6).trim();
              if (dataStr === '[DONE]') {
                done = true;
                break;
              }
              try {
                const data = JSON.parse(dataStr);
                if (data.type === 'context') {
                  finalMsgs[finalMsgs.length - 1].context = data.context_used;
                  updateActiveSession([...finalMsgs]);
                } else if (data.type === 'status') {
                  if (!assistantText) {
                    finalMsgs[finalMsgs.length - 1].content = `⏳ ${data.message}`;
                    updateActiveSession([...finalMsgs]);
                  }
                } else if (data.type === 'chunk') {
                  assistantText += data.content;
                  finalMsgs[finalMsgs.length - 1].content = assistantText;
                  updateActiveSession([...finalMsgs]);
                }
              } catch (e) {
                console.error("Error parsing JSON chunk:", e, dataStr);
              }
            }
          }
        }
      }
    } catch (err: any) {
      const failedMsgs = [...msgsWithLoading];
      if (failedMsgs[failedMsgs.length - 1].content.startsWith('⏳')) {
        failedMsgs.pop();
      }
      failedMsgs.push({ role: 'system', content: err.message || "เกิดข้อผิดพลาดในการเชื่อมต่อ" });
      updateActiveSession(failedMsgs);
    } finally {
      setLoading(false);
    }
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    sendMessage(input);
  };

  return (
    <div className="chat-layout">
      {isSidebarOpen && isMobile && (
        <div className="chat-sidebar-backdrop" onClick={() => setIsSidebarOpen(false)} />
      )}

      {isSidebarOpen && (
        <aside className={`chat-sidebar ${isMobile ? 'mobile' : ''}`}>
          <div className="chat-sidebar-top">
            <button type="button" className="chat-new-btn" onClick={createNewSession}>
              <span>+</span> แชทใหม่
            </button>
            {isMobile && (
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => setIsSidebarOpen(false)}
                aria-label="ปิดแถบประวัติ"
              >
                ✕
              </button>
            )}
          </div>
          <div className="chat-session-list">
            {sessions.map(session => (
              <div
                key={session.id}
                className={`chat-session-item ${session.id === activeSessionId ? 'active' : ''}`}
                onClick={() => {
                  setActiveSessionId(session.id);
                  if (isMobile) setIsSidebarOpen(false);
                }}
              >
                <span className="chat-session-title">{session.title}</span>
                <button
                  type="button"
                  className="chat-session-del"
                  onClick={(e) => deleteSession(e, session.id)}
                  title="ลบแชท"
                >
                  ✕
                </button>
              </div>
            ))}
          </div>
        </aside>
      )}

      <div className="chat-main">
        <div className="chat-topbar">
          <button
            type="button"
            className="btn btn-ghost"
            onClick={() => setIsSidebarOpen(!isSidebarOpen)}
            title="ซ่อน/แสดงประวัติแชท"
            style={{ padding: '0.3rem 0.55rem' }}
          >
            {isSidebarOpen ? '◀' : '☰'}
          </button>
          <span className="chat-topbar-title">{activeSession?.title || "ถามผู้ช่วย AI"}</span>
        </div>

        <div className="chat-messages">
          {messages.length === 0 ? (
            <div className="chat-welcome">
              <h3>ถามคำถามจากคลังวิดีโอบรรยาย</h3>
              <p>ผู้ช่วย AI จะค้นหาข้อมูลจากซับไตเติ้ลคลิปที่เกี่ยวข้องแล้วสรุปคำตอบพร้อมแนบคลิปอ้างอิงให้ครับ</p>
              <div className="chat-prompts">
                {STARTER_PROMPTS.map((prompt, idx) => (
                  <button
                    key={idx}
                    type="button"
                    className="chat-prompt-btn"
                    onClick={() => sendMessage(prompt)}
                    disabled={loading}
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            messages.map((msg, i) => (
              <div key={i} className={`chat-msg ${msg.role}`}>
                <div className="chat-bubble">
                  {msg.content.startsWith('⏳') ? (
                    <span className="chat-status-indicator">
                      <span className="chat-spinner" />
                      <span>{msg.content.replace('⏳', '').trim()}</span>
                    </span>
                  ) : (
                    msg.content
                  )}
                </div>

                {msg.context && msg.context.length > 0 && (
                  <div className="chat-refs">
                    <span className="chat-refs-label">คลิปอ้างอิงที่เกี่ยวข้อง</span>
                    {msg.context.map((ref, idx) => {
                      const videoData = videos.find(v => v.id === ref.video_id);
                      const firstMatch = ref.matches?.[0];
                      const timeParam = firstMatch?.start ? `?t=${Math.floor(firstMatch.start)}` : "";
                      return (
                        <a
                          key={idx}
                          href={`https://youtu.be/${ref.video_id}${timeParam}`}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="chat-ref-card"
                        >
                          <img
                            src={videoData?.thumbnail || `https://i.ytimg.com/vi/${ref.video_id}/mqdefault.jpg`}
                            alt={videoData?.title || "Video thumbnail"}
                            className="chat-ref-thumb"
                          />
                          <div className="chat-ref-info">
                            <span className="chat-ref-title">
                              {videoData?.title || `วิดีโอ ${ref.video_id}`}
                            </span>
                            <span className="chat-ref-cta">
                              เปิดดูใน YouTube {firstMatch?.timestamp ? `(${firstMatch.timestamp})` : ""}
                            </span>
                          </div>
                        </a>
                      );
                    })}
                  </div>
                )}
              </div>
            ))
          )}
          <div ref={messagesEndRef} />
        </div>

        <form className="chat-input-bar" onSubmit={handleSubmit}>
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="พิมพ์คำถามที่อยากรู้ได้เลย..."
            className="chat-input"
            disabled={loading}
          />
          <button type="submit" className="btn btn-primary" disabled={loading || !input.trim()}>
            {loading ? "กำลังตอบ..." : "ส่ง"}
          </button>
        </form>
      </div>
    </div>
  );
}
