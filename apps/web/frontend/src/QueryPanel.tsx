import { useEffect, useRef, useState } from 'react';
import { ArrowUp, ArrowUpRight, BookOpen, MessageCircle, SearchCode } from 'lucide-react';
import { cancelQueryRun, createChat, createQueryRun, fetchChat, fetchChatAvailability, fetchHistoricalRunCitation, fetchSkillStatus } from './api';
import type { ChatSession, QueryOutcome, QueryRun, SkillDiscovery } from './api';
import type { WikiPageSummary } from './types';
import { applyRun, createChatRequestGate, mergeChatDelta, terminalPrefix } from './chat-state';
import { SafeMarkdown } from './SafeMarkdown';
import type { ConversationPanelProps } from './ConversationWorkspace';
import { splitAnswerSections } from './answer-sections';

const labels: Record<QueryRun['execution_status'], string> = {
  queued: '排队中', starting: '准备 Wiki 查询视图', running: '回答中', cancel_requested: '正在取消',
  completed: '已结束', failed: '执行失败', cancelled: '已取消', interrupted: '已中断',
};

const outcomeLabels: Record<QueryOutcome, { label: string; detail: string }> = {
  PASS: { label: '回答完成', detail: '已绑定可核对的 Wiki 页面引用' },
  PARTIAL: { label: '部分回答', detail: '当前 Wiki 资料不足以完整回答' },
  BLOCKED: { label: '无法回答', detail: '查询受到限制，未能完成' },
  FAIL: { label: '查询失败', detail: '未能生成有效的查询结果' },
};

export default function QueryPanel({ knowledgeBaseId, snapshotId, pages, onNavigate, onVerify, navigationBusy,
  initialSessionId, question, setQuestion, onSessionSaved, setBusy, modeControl }: ConversationPanelProps & {
  knowledgeBaseId: string;
  snapshotId: string;
  pages: WikiPageSummary[];
  onNavigate: (pageId: string) => void;
  onVerify: (runId: string, question: string) => void;
  navigationBusy: boolean;
}) {
  const [chat, setChat] = useState<ChatSession | null>(null);
  const [historicalCitation, setHistoricalCitation] = useState<{
    runId: string;
    pageId: string;
    title: string;
    path: string;
    markdown: string;
  } | null>(null);
  const [selected, setSelected] = useState(initialSessionId);
  const selectedRef = useRef(initialSessionId);
  const serverChat = useRef<ChatSession | null>(null);
  const [pollRevision, setPollRevision] = useState(0);
  const [pending, setPending] = useState(false);
  const [loading, setLoading] = useState(!!initialSessionId);
  const [error, setError] = useState<string | null>(null);
  const [availability, setAvailability] = useState<'checking' | 'online' | 'offline' | 'unknown'>('checking');
  const [skillDiscovery, setSkillDiscovery] = useState<SkillDiscovery | null>(null);
  const [skillLoading, setSkillLoading] = useState(true);
  const [skillError, setSkillError] = useState<string | null>(null);
  const gate = useRef(createChatRequestGate()).current;
  const [pollError, setPollError] = useState<string | null>(null);
  const retry = useRef<{ question: string; chatId: string; key: string } | null>(null);
  const current = chat?.chat_id === selected ? chat : null;
  const active = current?.active ?? false;
  const last = current?.turns.at(-1);
  const outdated = !!current && current.snapshot_id !== snapshotId;
  const blocked = !!current && !current.active && !current.can_continue;
  const querySkill = skillDiscovery?.skills.find(skill => skill.name === 'wiki-query');
  const skillsRequired = skillDiscovery?.require_skills ?? (skillDiscovery?.runtime === 'trae-acp');
  const querySkillReady = !skillsRequired || querySkill?.status === 'available';
  const disabled = pending || loading || active || outdated || blocked || (!!selected && !current) || !!pollError;
  const canSend = !disabled && availability === 'online' && !skillLoading && !skillError
    && querySkillReady && !!question.trim();
  const transcript = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const stickToBottom = useRef(true);
  const suggestedPages = pages.filter(page => page.path !== 'index.md').slice(0, 2);

  useEffect(() => {
    const controller = new AbortController();
    async function refreshSkills() {
      setSkillLoading(true);
      setSkillError(null);
      try {
        const result = await fetchSkillStatus(controller.signal);
        if (!controller.signal.aborted) setSkillDiscovery(result);
      } catch (err) {
        if (!controller.signal.aborted) {
          setSkillError(err instanceof Error ? err.message : '无法检查 TRAE Skills');
        }
      } finally {
        if (!controller.signal.aborted) setSkillLoading(false);
      }
    }
    void refreshSkills();
    return () => controller.abort();
  }, [knowledgeBaseId]);

  async function recheckSkills() {
    setSkillLoading(true);
    setSkillError(null);
    try {
      setSkillDiscovery(await fetchSkillStatus());
    } catch (err) {
      setSkillError(err instanceof Error ? err.message : '无法检查 TRAE Skills');
    } finally {
      setSkillLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function refreshAvailability() {
      try {
        const online = await fetchChatAvailability(knowledgeBaseId, controller.signal);
        if (!controller.signal.aborted) setAvailability(online ? 'online' : 'offline');
      } catch {
        if (!controller.signal.aborted) setAvailability('unknown');
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(refreshAvailability, 5000);
      }
    }
    void refreshAvailability();
    return () => {
      controller.abort();
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [knowledgeBaseId]);

  useEffect(() => {
    if (transcript.current && stickToBottom.current) transcript.current.scrollTop = transcript.current.scrollHeight;
  }, [current?.turns]);

  useEffect(() => () => gate.reset(), [gate]);

  // Exactly one poll loop. A mutation pauses polling and invalidates any
  // in-flight GET before issuing its POST; stale callbacks cannot set state.
  useEffect(() => {
    if (!selected || pending) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function poll() {
      if (controller.signal.aborted || selectedRef.current !== selected) return;
      const ticket = gate.beginRead();
      if (ticket === null) return;
      try {
        const previous = serverChat.current?.chat_id === selected ? serverChat.current : null;
        const delta = await fetchChat(selected, controller.signal, terminalPrefix(previous));
        if (controller.signal.aborted || selectedRef.current !== selected || !gate.isCurrent(ticket)) return;
        if (delta.chat_id !== selected || delta.knowledge_base_id !== knowledgeBaseId) {
          throw new Error('会话响应与当前知识库不匹配');
        }
        const next = mergeChatDelta(previous, delta);
        serverChat.current = next;
        setChat(next);
        setPollError(null);
        setLoading(false);
        timer = setTimeout(poll, next.active ? 600 : 2500);
      } catch (err) {
        if (controller.signal.aborted || selectedRef.current !== selected || !gate.isCurrent(ticket)) return;
        // A full reload repairs a cursor mismatch on the next poll.
        serverChat.current = null;
        setPollError(err instanceof Error ? err.message : '会话读取失败');
        setLoading(false);
        timer = setTimeout(poll, 3000);
      }
    }
    void poll();
    return () => { controller.abort(); if (timer !== undefined) clearTimeout(timer); };
  }, [selected, pending, pollRevision, knowledgeBaseId, gate]);

  async function submit() {
    const value = question.trim();
    if (!canSend) return;
    const ticket = gate.beginMutation();
    if (ticket === null) return;
    setPending(true);
    setBusy(true);
    setError(null);
    try {
      let id = selected;
      if (!id) {
        const created = await createChat(knowledgeBaseId, snapshotId);
        if (!gate.isCurrent(ticket)) return;
        id = created.chat_id;
        onSessionSaved({ id, title: value, date: created.created_at, mode: 'query' });
        setChat(created);
        serverChat.current = null;
        selectedRef.current = id;
        setSelected(id);
      }
      if (retry.current?.question !== value || retry.current?.chatId !== id) {
        retry.current = { question: value, chatId: id, key: crypto.randomUUID() };
      }
      const run = await createQueryRun(knowledgeBaseId, value, retry.current.key, snapshotId, id);
      if (!gate.isCurrent(ticket)) return;
      retry.current = null;
      onSessionSaved({
        id,
        title: current?.turns[0]?.request.input.question || current?.title || value,
        date: run.created_at ?? new Date().toISOString(),
        mode: 'query',
      });
      setQuestion('');
      // POST success already proves submission. A failed GET must not make
      // the user resend an accepted question with a new idempotency key.
      setChat(old => old ? applyRun(old, run) : old);
    } catch (err) {
      if (gate.isCurrent(ticket)) setError(err instanceof Error ? err.message : '问题提交失败');
    } finally {
      if (gate.finishMutation(ticket)) {
        setPending(false);
        setBusy(false);
        // Restart polling even when React batches pending=true and false.
        setPollRevision(value => value + 1);
      }
    }
  }

  async function cancel() {
    if (!last || !current?.active || pending) return;
    const ticket = gate.beginMutation();
    if (ticket === null) return;
    setPending(true);
    setBusy(true);
    setError(null);
    try {
      const run = await cancelQueryRun(last.run_id);
      if (gate.isCurrent(ticket)) setChat(old => old ? applyRun(old, run) : old);
    } catch (err) {
      if (gate.isCurrent(ticket)) setError(err instanceof Error ? err.message : '取消失败');
    } finally {
      if (gate.finishMutation(ticket)) {
        setPending(false);
        setBusy(false);
        // Restart polling even when React batches pending=true and false.
        setPollRevision(value => value + 1);
      }
    }
  }

  return (
    <section className="reader-query-panel" aria-label="对话记录">
      {!skillLoading && (skillError || !querySkillReady) && <div className="chat-skill-status">
        <button type="button" onClick={() => void recheckSkills()}
          aria-label="重新检查 wiki-query Skill">重新检查技能</button>
      </div>}
      <div className="chat-transcript" ref={transcript} aria-live="polite" onScroll={event => {
        const { scrollTop, clientHeight, scrollHeight } = event.currentTarget;
        stickToBottom.current = scrollHeight - clientHeight - scrollTop < 32;
      }}>
        {!current?.turns.length && <div className="chat-empty">
          <span className="chat-empty-icon"><MessageCircle size={26} aria-hidden="true" /></span>
          <strong>{loading ? '正在加载对话…' : '向知识库提问'}</strong>
          {!loading && !selected && <p className="chat-empty-description">从 Wiki 里找答案，适合快速了解模块职责、常用流程和项目约定。</p>}
          {!disabled && availability === 'online' && suggestedPages.length > 0 && (
            <div className="chat-suggestions">
              {suggestedPages.map(page => (
                <button key={page.page_id} type="button" onClick={() => {
                  setQuestion(`请简要介绍「${page.title}」，并引用相关 Wiki 页面。`);
                  composer.current?.focus();
                }}>
                  {page.title} <ArrowUpRight size={15} aria-hidden="true" />
                </button>
              ))}
            </div>
          )}
        </div>}
        {current?.turns.map(turn => {
          const result = turn.query_result;
          const answerSections = result ? splitAnswerSections(result.answer) : null;
          return <section className="chat-turn" key={turn.run_id}>
            <div className="chat-user-message">{turn.request.input.question}</div>
            <div className="chat-agent-message">
              {result ? <>
                <div className="chat-answer-status" data-outcome={result.outcome}
                  role="status"
                  aria-label={`回答状态：${outcomeLabels[result.outcome].label}（${result.outcome}）`}>
                  <strong>{outcomeLabels[result.outcome].label}</strong>
                  <span>{outcomeLabels[result.outcome].detail}</span>
                </div>
                <div className="markdown-body chat-markdown">
                  <SafeMarkdown markdown={answerSections?.answer ?? result.answer} />
                </div>
                {answerSections?.footnotes && <details className="chat-generated-footnotes">
                  <summary>
                    <span className="chat-generated-footnotes-title">模型生成的补充说明</span>
                    <span className="chat-generated-footnotes-note">未经独立验证</span>
                  </summary>
                  <div className="chat-generated-footnotes-content">
                    <div className="markdown-body chat-markdown">
                      <SafeMarkdown markdown={answerSections.footnotes} />
                    </div>
                  </div>
                </details>}
                {result.citations.length > 0 && <section className="reader-query-citation-section"
                  aria-label="Wiki 页面引用">
                  <div className="reader-query-citation-heading">Wiki 页面引用</div>
                  <ul className="reader-query-citations">
                    {result.citations.map(citation => (
                      <li key={citation.page_id}>
                        <button type="button" disabled={navigationBusy}
                          onClick={async () => {
                            if (result.snapshot_id === snapshotId) {
                              onNavigate(citation.page_id);
                              return;
                            }
                            try {
                              const historical = await fetchHistoricalRunCitation(turn.run_id, citation.page_id);
                              const page = historical.page;
                              setHistoricalCitation({
                                runId: turn.run_id,
                                pageId: citation.page_id,
                                title: typeof page.title === 'string' ? page.title : citation.page_id,
                                path: typeof page.path === 'string' ? page.path : '',
                                markdown: typeof page.markdown === 'string' ? page.markdown : '',
                              });
                            } catch (cause) {
                              setError(cause instanceof Error ? cause.message : '无法读取历史 Wiki 引用');
                            }
                          }}><BookOpen size={14} aria-hidden="true" />
                          {pages.find(page => page.page_id === citation.page_id)?.title
                            ?? (historicalCitation?.runId === turn.run_id && historicalCitation.pageId === citation.page_id
                              ? historicalCitation.title : citation.page_id)}
                          {result.snapshot_id !== snapshotId ? ' · 历史版本' : ''}
                        </button>
                      </li>
                    ))}
                  </ul>
                </section>}
                {historicalCitation?.runId === turn.run_id && <section className="reader-query-citation-section"
                  aria-label="历史 Wiki 页面内容">
                  <div className="reader-query-citation-heading">
                    {historicalCitation.title}
                    {historicalCitation.path && <small> · {historicalCitation.path}</small>}
                  </div>
                  <div className="markdown-body chat-markdown">
                    <SafeMarkdown markdown={historicalCitation.markdown} />
                  </div>
                  <button type="button" onClick={() => setHistoricalCitation(null)}>关闭历史页面</button>
                </section>}
                <button type="button" className="chat-verify" disabled={navigationBusy}
                  onClick={() => onVerify(turn.run_id, turn.request.input.question)}>
                  <SearchCode size={15} aria-hidden="true" /> 用深度模式核查
                </button>
              </> : <>
                <small>{labels[turn.execution_status]}</small>
                {turn.failure_message && <p role="alert">{turn.failure_message}</p>}
                {turn.preview && <><div className="markdown-body chat-markdown"><SafeMarkdown markdown={turn.preview} /></div><small>生成中 · 尚未校验</small></>}
              </>}
            </div>
          </section>;
        })}
      </div>
      {outdated && <p>Wiki 快照已变化，历史回答仅供参考，请新建会话。</p>}
      {blocked && <p>上一轮未可靠完成或会话已达上限，请新建会话。</p>}
      {pollError && <p role="alert">{pollError}，正在重新连接…</p>}
      {error && <p role="alert">{error}</p>}
      <form className="chat-compose" onSubmit={event => { event.preventDefault(); void submit(); }}>
        {availability !== 'online' && <p className="chat-availability" role="status">
          {availability === 'offline' ? '对话服务离线。启动 TRAE Query Worker 后即可发送。'
            : availability === 'checking' ? '正在检查对话服务…' : '暂时无法确认对话服务状态，正在重试。'}
        </p>}
        {skillLoading && <p className="chat-skill-warning" role="status">正在检查 wiki-query Skill…</p>}
        {!skillLoading && skillError && <p className="chat-skill-warning" role="alert">
          无法检查 wiki-query Skill，暂不可查询：{skillError}
        </p>}
        {!skillLoading && !skillError && !querySkillReady && <p className="chat-skill-warning" role="alert">
          wiki-query Skill 不可用（{querySkill?.message ?? '未发现 Skill'}）。请先安装并启用它，再重新检查。
        </p>}
        <label className="visually-hidden" htmlFor="wiki-query-question">问题</label>
        <textarea ref={composer} id="wiki-query-question" value={question} maxLength={4000}
          onChange={event => setQuestion(event.target.value)} disabled={disabled}
          placeholder={current?.turns.length ? '继续追问…' : '例如：这个模块主要负责什么？'} rows={3} />
        <div className="chat-compose-actions">
          {modeControl}
          <button className="chat-send" type="submit" disabled={!canSend}><ArrowUp size={16} aria-hidden="true" /> 发送</button>
          {current?.active && <button type="button" onClick={() => void cancel()}
            disabled={pending || last?.execution_status === 'cancel_requested'}>停止生成</button>}
        </div>
      </form>
    </section>
  );
}
