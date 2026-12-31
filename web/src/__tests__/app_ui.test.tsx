import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from '../App';
import { pickRandomRecommendations, RECOMMENDATION_POOLS } from '../lib/recommendations';
import type { AgentSseEvent, HealthInfo } from '../types/search';

const READY_HEALTH: HealthInfo = {
  status: 'ok',
  ready: true,
  city: '多垂类',
  verticals: ['美食', '旅游', '美妆', '育儿'],
  snapshot: '2026-09-03',
  provider: 'offline',
  model: 'local-rules',
  mode: 'dual',
  counts: { community: 4251, curated: 1052 },
  message: '',
};

function makeSseResponse(events: AgentSseEvent[]): Response {
  const encoder = new TextEncoder();
  const payload = events
    .map((ev) => `event: ${ev.event}\ndata: ${JSON.stringify(ev)}\n\n`)
    .join('');
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(payload));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
  });
}

function makeControlledSseResponse() {
  const encoder = new TextEncoder();
  let streamCtrl!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      streamCtrl = controller;
    },
  });
  return {
    response: new Response(stream, {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
    }),
    push(ev: AgentSseEvent) {
      streamCtrl.enqueue(encoder.encode(`event: ${ev.event}\ndata: ${JSON.stringify(ev)}\n\n`));
    },
    close() {
      streamCtrl.close();
    },
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe('Agentic Search Desktop UI', () => {
  it('shows unified 生活漫游 branding before and after health check and first SSE event', async () => {
    const ctrl = makeControlledSseResponse();
    let resolveHealth!: (response: Response) => void;
    const pending = new Promise<Response>(resolve => { resolveHealth = resolve; });
    vi.stubGlobal('fetch', vi.fn((url: string) => url.startsWith('/api/health') ? pending : ctrl.response));
    render(<App />);
    expect(document.title).toBe('生活漫游 · 本地攻略问答');
    expect(document.body).not.toHaveTextContent(/北京漫游|想在北京|离线本地模式/);
    expect(screen.getByRole('textbox')).toHaveAttribute('aria-label', '输入生活攻略问题');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '夜奶' } });
    await act(async () => resolveHealth(Response.json({
      ...READY_HEALTH, provider: 'live',
    })));
    expect(await screen.findByText('在线')).toBeVisible();
    expect(screen.getByLabelText(/在线模型模式/)).toBeInTheDocument();
    expect(screen.getByRole('textbox')).toHaveValue('夜奶');
    fireEvent.click(screen.getByRole('button', { name: '发送问题' }));
    // Source panel starts collapsed for a clean reading view; open it via header toggle.
    expect(screen.queryByLabelText('参考资料栏')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /^参考资料/ }));
    expect(screen.getByText('并行查找精选库与社区库中的生活攻略…')).toBeVisible();
    await act(async () => ctrl.push({
      event: 'start', request_id: 'init', city: '多垂类', query: '夜奶',
      provider: 'live', mode: 'dual', model: 'test', snapshot: '2026-09-03',
    }));
    expect(screen.getByText('并行查找精选库与社区库中的生活攻略…')).toBeVisible();
    expect(document.body).not.toHaveTextContent('北京出行');
    await act(async () => ctrl.close());
  });

  it('renders split bold markers as strong text with safe clickable citations', async () => {
    const ctrl = makeControlledSseResponse();
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url.startsWith('/api/health')
      ? Response.json(READY_HEALTH) : ctrl.response));
    render(<App />);
    await screen.findByText('生活漫游');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: '发车点' } });
    fireEvent.click(screen.getByRole('button', { name: '发送问题' }));
    const request_id = 'bold';
    await act(async () => {
      ctrl.push({ event: 'start', request_id, mode: 'dual', query: '发车点',
        city: '多垂类', provider: 'live', model: 'test', snapshot: '2026-09-03' });
      ctrl.push({ event: 'sources', request_id, items: [
        { ref: 1, post_id: 'p1', title: '乘车帖', excerpt: '前门发车', published_at: null, via: [] },
      ] });
      ctrl.push({ event: 'answer_delta', request_id, text: '地点是*' });
    });
    const log = screen.getByRole('log');
    expect(log).not.toHaveTextContent('*');
    await act(async () => ctrl.push({ event: 'answer_delta', request_id, text: '*前门[1' }));
    expect(within(log).getByText('前门').tagName).toBe('STRONG');
    expect(log).not.toHaveTextContent('[1');
    await act(async () => ctrl.push({ event: 'answer_delta', request_id, text: ']箭楼*' }));
    expect(log).not.toHaveTextContent('*');
    const answer = '地点是**前门[1]箭楼**，**<img src=x>**[99]';
    await act(async () => {
      ctrl.push({ event: 'answer_delta', request_id, text: '*，**<img src=x>**[99]' });
      ctrl.push({ event: 'done', request_id, answer, kind: 'answer', rounds: 1, failed_calls: [],
        conflict: false, usage: [], citations: { valid: [1], invalid: ['99'], missing: false, warning: true } });
      ctrl.close();
    });
    expect(log).not.toHaveTextContent('*');
    expect(log.querySelector('img')).toBeNull();
    expect(within(log).getByText('<img src=x>').tagName).toBe('STRONG');
    expect(within(log).getByText('无法核对')).toBeVisible();
    const ref = within(log).getByRole('button', { name: '查看第 1 轮回答的第 1 条参考资料' });
    fireEvent.click(ref);
    expect(ref).toHaveAttribute('aria-pressed', 'true');
  });

  it('shows corpus scope, recommendation and routing diagnostics on an empty search', async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const verticals = ['美食', '旅游', '美妆', '育儿'];
      if (String(input).startsWith('/api/health')) {
        return Response.json({ ...READY_HEALTH, verticals });
      }
      const call = { request_id: 'empty-1', tool: 'tag_search', call_id: 'r1-1', round: 1 };
      return makeSseResponse([
        { event: 'start', request_id: 'empty-1', verticals, mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: '测试', provider: 'offline', model: 'local-rules' },
        { event: 'tool_start', ...call, query: '测试', tag_ids: ['travel_test'], routing: { l1: ['旅游'], l3: ['景点'], confidence: 0.9 } },
        { event: 'tool_end', ...call, status: 'empty', fallback: 'l2', retrieval_mode: 'hybrid', gated_entities: ['北京野生动物园'], hits: [] },
        { event: 'sources', request_id: 'empty-1', items: [] },
        { event: 'done', request_id: 'empty-1', answer: '无法确认', kind: 'empty', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: null },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);
    render(<App />);
    expect(await screen.findByLabelText(/4 垂类（美食·旅游·美妆·育儿）/)).toBeVisible();
    const beautyBtn = screen.getByRole('button', { name: /^美妆/ });
    const beautyQuery = beautyBtn.querySelector('.rec-card-query')?.textContent ?? '';
    await user.click(beautyBtn);
    const box = screen.getByRole('textbox', { name: '输入生活攻略问题' });
    expect(box).toHaveValue(beautyQuery);
    expect(RECOMMENDATION_POOLS.beauty.some((q) => q.query === beautyQuery)).toBe(true);
    expect(fetchMock.mock.calls.filter(([url]) => String(url).startsWith('/api/search'))).toHaveLength(0);
    fireEvent.change(box, { target: { value: '北京野生动物园门票怎么预约' } });
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await user.click(await screen.findByRole('button', { name: /未命中资料/ }));
    for (const text of ['混合检索', 'L1 旅游 → L3 景点', '回退至 L2', '未匹配专名「北京野生动物园」']) {
      expect(screen.getByText(text)).toBeVisible();
    }
    await user.click(screen.getByRole('button', { name: /^参考资料/ }));
    expect(screen.getByText('本轮未找到相关资料')).toBeVisible();
  });

  it('fills recommended question without fetching, protects existing draft, and sends edited text', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith('/api/health')) {
        return new Response(JSON.stringify(READY_HEALTH), { status: 200 });
      }
      return makeSseResponse([
        { event: 'start', request_id: 'r1', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: 'edited', provider: 'offline', model: 'local-rules' },
        { event: 'sources', request_id: 'r1', items: [] },
        { event: 'answer_delta', request_id: 'r1', text: '测试回复' },
        { event: 'done', request_id: 'r1', answer: '测试回复', kind: 'answer', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: null },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<App />);

    await waitFor(() => expect(screen.getByLabelText(/快照 2026-09-03/)).toBeInTheDocument());

    const foodBtn = screen.getByRole('button', { name: /^美食/ });
    const foodQuery = foodBtn.querySelector('.rec-card-query')?.textContent ?? '';
    await user.click(foodBtn);
    const textarea = screen.getByRole('textbox', { name: '输入生活攻略问题' }) as HTMLTextAreaElement;
    expect(textarea.value).toBe(foodQuery);
    // Only /api/health was called — clicking recommendation must not call /api/search.
    expect(fetchMock.mock.calls.filter((c) => String(c[0]).startsWith('/api/search'))).toHaveLength(0);

    // Clicking another recommendation while draft is non-empty asks to replace or keep.
    await user.click(screen.getByRole('button', { name: /^旅游/ }));
    expect(screen.getByText(/输入框已有草稿/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '保留原文' }));
    expect(textarea.value).toBe(foodQuery);

    // Edit text and submit
    await user.type(textarea, ' 减糖版');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    await waitFor(() => {
      const log = screen.getByRole('log', { name: '问答记录' });
      expect(within(log).getByRole('heading', { level: 2, name: `${foodQuery} 减糖版` })).toBeInTheDocument();
    });
  });

  it('guards empty input, over-1000-char input, IME composition Enter, and Shift+Enter newline', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/health')) {
        return new Response(JSON.stringify(READY_HEALTH), { status: 200 });
      }
      throw new Error('Unexpected search call');
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<App />);
    await waitFor(() => expect(screen.getByLabelText(/快照 2026-09-03/)).toBeInTheDocument());
    const textarea = screen.getByRole('textbox', { name: '输入生活攻略问题' });

    // Blank input pressing Enter does not send
    fireEvent.change(textarea, { target: { value: '   ' } });
    fireEvent.keyDown(textarea, { key: 'Enter' });
    expect(screen.getByRole('alert')).toHaveTextContent('不能发送空白内容');

    // Over 1000 chars blocked
    fireEvent.change(textarea, { target: { value: '北'.repeat(1001) } });
    fireEvent.keyDown(textarea, { key: 'Enter' });
    expect(screen.getByRole('alert')).toHaveTextContent('超过 1000 字符上限');

    // IME composition Enter does not send
    fireEvent.change(textarea, { target: { value: '地坛公园' } });
    fireEvent.compositionStart(textarea);
    fireEvent.keyDown(textarea, { key: 'Enter' });
    fireEvent.compositionEnd(textarea);

    // Shift + Enter does not send
    fireEvent.keyDown(textarea, { key: 'Enter', shiftKey: true });

    expect(fetchMock.mock.calls.filter((c) => String(c[0]).startsWith('/api/search'))).toHaveLength(0);
  });

  it('supports cross-turn [1] inspection, zero-hit right panel persistence, return to latest, and XSS-safe rendering', async () => {
    let callNum = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/health')) {
        return new Response(JSON.stringify(READY_HEALTH), { status: 200 });
      }
      callNum += 1;
      if (callNum === 1) {
        return makeSseResponse([
          { event: 'start', request_id: 'req-1', mode: 'dual', city: '北京', snapshot: '2026-09-03', query: '地坛路线', provider: 'offline', model: 'local-rules-v1' },
          { event: 'tool_start', request_id: 'req-1', round: 1, call_id: 'r1-1', tool: 'tag_search', query: '地坛', tag_ids: ['metro'] },
          { event: 'tool_end', request_id: 'req-1', round: 1, call_id: 'r1-1', tool: 'tag_search', status: 'ok', hits: [{ post_id: 'xhs:1', title: '地坛路线原帖', published_at: '2026-05-30', rank: 1 }], elapsed_ms: 5 },
          {
            event: 'sources',
            request_id: 'req-1',
            items: [
              {
                ref: 1,
                post_id: 'xhs:1',
                title: '地坛路线原帖',
                published_at: '2026-05-30',
                excerpt: '和平里北街D口出 <script>window.__xss=1</script>',
                via: [{ round: 1, call_id: 'r1-1', tool: 'tag_search', rank: 1 }],
              },
              {
                ref: 2,
                post_id: 'xhs:2',
                title: '',
                published_at: null,
                excerpt: '其他候选资料内容',
                via: [{ round: 1, call_id: 'r1-2', tool: 'community_search', rank: 1 }],
              },
            ],
          },
          { event: 'answer_delta', request_id: 'req-1', text: '走和平里北街D口 [1] <b>safe</b> [99]' },
          {
            event: 'done',
            request_id: 'req-1',
            answer: '走和平里北街D口 [1] <b>safe</b> [99]',
            kind: 'answer',
            rounds: 1,
            ms: 42,
            failed_calls: [],
            conflict: false,
            usage: [],
            citations: { valid: [1], invalid: ['99'], missing: false, warning: true },
          },
        ]);
      }
      // Second turn: zero hits empty state
      return makeSseResponse([
        { event: 'start', request_id: 'req-2', mode: 'dual', city: '北京', snapshot: '2026-09-03', query: '轮椅租借点', provider: 'offline', model: 'local-rules-v1' },
        { event: 'sources', request_id: 'req-2', items: [] },
        { event: 'answer_delta', request_id: 'req-2', text: '本地资料未找到匹配证据。' },
        {
          event: 'done',
          request_id: 'req-2',
          answer: '本地资料未找到匹配证据。',
          kind: 'empty',
          rounds: 1,
          failed_calls: [],
          conflict: false,
          usage: [],
          citations: null,
        },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    const { container } = render(<App />);

    const homeInput = await screen.findByRole('textbox', { name: '输入生活攻略问题' });
    await user.type(homeInput, '地坛路线');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    await waitFor(() => expect(screen.getByText(/走和平里北街D口/)).toBeInTheDocument());
    // Source panel stays collapsed by default until user opens it or clicks a citation.
    expect(screen.queryByLabelText('参考资料栏')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /查看本轮 2 篇资料/ }));
    await waitFor(() => expect(screen.getByText('地坛路线原帖')).toBeInTheDocument());
    // XSS check: raw HTML tags rendered as plain text, not executed DOM nodes.
    expect(container.querySelector('script')).toBeNull();
    expect(screen.getByText(/<b>safe<\/b>/)).toBeInTheDocument();
    // Invalid citation [99] is marked non-clickable
    expect(screen.getByText('无法核对')).toBeInTheDocument();
    // Other sources collapsed by default
    expect(screen.getByRole('button', { name: /其他检索资料（1 篇）/ })).toHaveAttribute('aria-expanded', 'false');
    const trace = screen.getByRole('button', { name: '已检索 1 轮 · 2 篇资料' });
    const elapsed = screen.getByText('总耗时 42 ms');
    expect(elapsed).not.toBeVisible();
    await user.click(trace);
    expect(elapsed).toBeVisible();
    await user.click(trace);

    // Closing the drawer hides it; clicking a citation reopens it directly.
    await user.click(screen.getByRole('button', { name: '收起参考资料' }));
    expect(screen.queryByLabelText('参考资料栏')).not.toBeInTheDocument();

    // Send second turn -> open panel -> empty state in right panel
    const followUpInput = screen.getByRole('textbox', { name: '输入追问内容' });
    await user.type(followUpInput, '附近有轮椅租借点吗？');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    await waitFor(() => expect(screen.getByText('本地资料未找到匹配证据。')).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: /^参考资料/ }));
    expect(screen.getByText('本轮未找到相关资料')).toBeInTheDocument();

    // Collapse panel and click Turn 1's [1] -> automatically opens panel to Turn 1's source
    await user.click(screen.getByRole('button', { name: '收起参考资料' }));
    await user.click(screen.getByRole('button', { name: /查看第 1 轮回答的第 1 条参考资料/ }));
    expect(screen.getByText('地坛路线原帖')).toBeInTheDocument();
    expect(screen.getByText(/正在回看第 1 轮资料/)).toBeInTheDocument();

    // Return to latest restores empty state
    await user.click(screen.getByRole('button', { name: '回到最新回答' }));
    expect(screen.getByText('本轮未找到相关资料')).toBeInTheDocument();
  });

  it('handles stop generation without losing draft, retry without overwriting new draft, and mid-stream disconnect', async () => {
    const ctrl1 = makeControlledSseResponse();
    let searchCount = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/health')) {
        return new Response(JSON.stringify(READY_HEALTH), { status: 200 });
      }
      searchCount += 1;
      if (searchCount === 1) {
        return ctrl1.response;
      }
      // Second call (retry): simulate sudden stream close without done event
      const ctrl2 = makeControlledSseResponse();
      ctrl2.push({
        event: 'start',
        request_id: 'req-retry',
        mode: 'dual',
        city: '北京',
        snapshot: '2026-09-03',
        query: '八达岭直通车',
        provider: 'offline',
        model: 'local-rules-v1',
      });
      ctrl2.push({ event: 'answer_delta', request_id: 'req-retry', text: '重试已收到的部分内容' });
      ctrl2.close();
      return ctrl2.response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<App />);

    await user.type(await screen.findByRole('textbox', { name: '输入生活攻略问题' }), '八达岭直通车');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    await act(async () => {
      ctrl1.push({
        event: 'start',
        request_id: 'req-stop',
        mode: 'dual',
        city: '北京',
        snapshot: '2026-09-03',
        query: '八达岭直通车',
        provider: 'offline',
        model: 'local-rules-v1',
      });
      ctrl1.push({ event: 'answer_delta', request_id: 'req-stop', text: '半截回答内容' });
    });

    await waitFor(() => expect(screen.getByText('半截回答内容')).toBeInTheDocument());

    // User edits next draft while generating
    const resultInput = screen.getByRole('textbox', { name: '输入追问内容' }) as HTMLTextAreaElement;
    await user.type(resultInput, '我的新草稿');

    // Click Stop
    await user.click(screen.getByRole('button', { name: '停止生成' }));
    await waitFor(() => expect(screen.getByText('已停止 · 回答未完成')).toBeInTheDocument());

    // Late chunk after stop must be ignored
    await act(async () => {
      try {
        ctrl1.push({ event: 'answer_delta', request_id: 'req-stop', text: '绝不该出现的迟到内容' });
      } catch {
        // stream already cancelled
      }
    });
    expect(screen.queryByText(/绝不该出现的迟到内容/)).not.toBeInTheDocument();

    // Retry must NOT wipe the user's new draft
    await user.click(screen.getByRole('button', { name: '重新生成' }));
    await waitFor(() => expect(screen.getByText('重试已收到的部分内容')).toBeInTheDocument());
    await waitFor(() => {
      const log = screen.getByRole('log', { name: '问答记录' });
      expect(within(log).getByText(/连接在完成前意外中断/)).toBeInTheDocument();
    });
    await user.click(screen.getByRole('button', { name: /^参考资料/ }));
    expect(within(screen.getByLabelText('参考资料栏')).getByText('中断前未返回资料')).toBeInTheDocument();
    expect(resultInput.value).toBe('我的新草稿');

    // Clicking 新对话 with non-empty draft asks for confirmation
    await user.click(screen.getByRole('button', { name: '新对话' }));
    expect(screen.getByRole('alertdialog', { name: '确认开始新对话' })).toBeInTheDocument();
  });

  it('distinguishes pre-send HTTP 503 failure from zero-hit empty state', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/health')) {
        return new Response(JSON.stringify(READY_HEALTH), { status: 200 });
      }
      return new Response(JSON.stringify({ detail: '本地精选库未就绪，请检查索引。' }), {
        status: 503,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<App />);

    await user.type(await screen.findByRole('textbox', { name: '输入生活攻略问题' }), '地坛公园');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    await waitFor(() => expect(screen.getByText(/发送失败：本地精选库未就绪/)).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: /^参考资料/ }));
    const panel = screen.getByLabelText('参考资料栏');
    expect(within(panel).getByText('请求未能发出')).toBeInTheDocument();
    expect(within(panel).queryByText('本轮未找到相关资料')).not.toBeInTheDocument();
  });

  it('renders composed paragraphs and bullet lists cleanly with clickable citations and XSS safety', async () => {
    const answer = [
      '黄皮选粉色口红建议优先带灰调或棕调，避开荧光感。',
      '',
      '- **橘朵 #P12**：灰调玫瑰豆沙粉，显白且遮盖力够。',
      '- **美宝莲 #135**：带棕调复古粉，偏成熟。<img src=x>[1]',
    ].join('\n');
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/health')) {
        return Response.json(READY_HEALTH);
      }
      return makeSseResponse([
        { event: 'start', request_id: 'list-1', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: '口红', provider: 'live', model: 'deepseek-flash' },
        { event: 'sources', request_id: 'list-1', items: [{ ref: 1, post_id: 'p1', title: '口红攻略', excerpt: '灰调玫瑰豆沙粉', published_at: '2026-05-01', via: [] }] },
        { event: 'answer_delta', request_id: 'list-1', text: answer },
        { event: 'done', request_id: 'list-1', answer, kind: 'answer', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: { valid: [1], invalid: [], missing: false, warning: false } },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<App />);
    const input = await screen.findByRole('textbox', { name: '输入生活攻略问题' });
    await user.type(input, '口红');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    const log = await screen.findByRole('log', { name: '问答记录' });
    await waitFor(() => expect(within(log).getByRole('list')).toBeInTheDocument());
    const items = within(within(log).getByRole('list')).getAllByRole('listitem');
    expect(items).toHaveLength(2);
    expect(items[0]).not.toHaveTextContent(/^\s*-/);
    expect(within(items[0]).getByText('橘朵 #P12').tagName).toBe('STRONG');
    expect(log.querySelector('img')).toBeNull();
    expect(items[1]).toHaveTextContent('<img src=x>');

    const refBtn = within(items[1]).getByRole('button', { name: '查看第 1 轮回答的第 1 条参考资料' });
    await user.click(refBtn);
    expect(refBtn).toHaveAttribute('aria-pressed', 'true');
  });

  it('appends continuation after early verified first paragraph, keeps citations clickable, and records monotonic timings', async () => {
    const ctrl = makeControlledSseResponse();
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input).startsWith('/api/health')) {
          return Response.json({
            ...READY_HEALTH,
            provider: 'live',
            model: 'deepseek-flash',
          });
        }
        return ctrl.response;
      }),
    );

    const user = userEvent.setup();
    render(<App />);
    const input = await screen.findByRole('textbox', { name: '输入生活攻略问题' });
    await user.type(input, '不用烤箱怎么做芝士蛋糕？');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    const request_id = 'early-lead-req-1';
    await act(async () => {
      ctrl.push({
        event: 'start',
        request_id,
        mode: 'dual',
        city: '多垂类',
        snapshot: '2026-09-03',
        query: '不用烤箱怎么做芝士蛋糕？',
        provider: 'live',
        model: 'deepseek-flash',
      });
      ctrl.push({
        event: 'sources',
        request_id,
        items: [
          { ref: 1, post_id: 'p1', title: '免烤芝士配方', excerpt: '饼干碎压底冷藏4小时', published_at: '2026-05-01', via: [] },
          { ref: 2, post_id: 'p2', title: '低糖酸奶版', excerpt: '酸奶替代一半淡奶油', published_at: '2026-06-01', via: [] },
        ],
      });
    });

    // Progress hints & source panel must NOT count as visible formal answer.
    expect(window.__agenticMetrics?.turns[0].timing.firstVisibleMonotonicMs).toBeNull();

    // Emit fixed verified first paragraph BEFORE continuation arrives.
    const firstPara = '免烤箱芝士蛋糕可将饼干碎与黄油压实作底，冷藏4小时定型。[1]';
    await act(async () => {
      ctrl.push({ event: 'answer_delta', request_id, text: firstPara });
    });

    const log = screen.getByRole('log', { name: '问答记录' });
    expect(within(log).getByText(/免烤箱芝士蛋糕可将饼干碎与黄油压实作底/)).toBeVisible();
    // Citation [1] is clickable immediately while continuation is still streaming!
    const ref1 = within(log).getByRole('button', { name: '查看第 1 轮回答的第 1 条参考资料' });
    await user.click(ref1);
    expect(ref1).toHaveAttribute('aria-pressed', 'true');
    const firstVisibleMs = window.__agenticMetrics?.turns[0].timing.firstVisibleMonotonicMs;
    expect(typeof firstVisibleMs).toBe('number');
    expect(window.__agenticMetrics?.turns[0].timing.completeMonotonicMs).toBeNull();

    // Append continuation and finish.
    const contPara = '\n\n偏好低糖版本可用酸奶替代一半淡奶油，口感更清爽。[2]';
    await act(async () => {
      ctrl.push({ event: 'answer_delta', request_id, text: contPara });
      ctrl.push({
        event: 'done',
        request_id,
        ms: 2800,
        answer: firstPara + contPara,
        kind: 'answer',
        rounds: 1,
        failed_calls: [],
        conflict: false,
        usage: [],
        citations: { valid: [1, 2], invalid: [], missing: false, warning: false },
        timing: { total_ms: 2800, first_answer_ms: 1750, early_first_paragraph: true },
      });
      ctrl.close();
    });

    // First paragraph remains verbatim and continuation is appended without duplication.
    expect(within(log).getAllByText(/免烤箱芝士蛋糕可将饼干碎与黄油压实作底/)).toHaveLength(1);
    expect(within(log).getByText(/偏好低糖版本可用酸奶替代一半淡奶油/)).toBeVisible();

    const metrics = window.__agenticMetrics;
    expect(metrics?.summary.answeredCount).toBe(1);
    expect(metrics?.summary.earlyFirstParagraphCount).toBe(1);
    expect(metrics?.summary.earlyFirstParagraphCoverage).toBe(1);
    const aligned = metrics?.summary.byRequestId[request_id];
    expect(aligned?.timing.backendFirstAnswerMs).toBe(1750);
    expect(aligned?.timing.earlyFirstParagraph).toBe(true);
    expect(typeof aligned?.timing.completeLatencyMs).toBe('number');
  });

  it('deduplicates repeated source titles and toggles long excerpt expansion', async () => {
    const longBody = '用消化饼干压底，奶油奶酪加酸奶和吉利丁搅匀冷藏四小时即可定型，不需要烤箱也能做出顺滑细腻的芝士蛋糕口感，适合新手在家尝试制作，记得提前软化奶油奶酪并过筛减少颗粒感，脱模前用热毛巾敷一下模具边缘会更平整，最后撒一层可可粉或焦糖碎口感层次更好。';
    const title = '免烤箱0难度芝士蛋糕';
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).startsWith('/api/health')) {
        return Response.json(READY_HEALTH);
      }
      return makeSseResponse([
        { event: 'start', request_id: 'dedup-1', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: '芝士蛋糕', provider: 'offline', model: 'local-rules' },
        {
          event: 'sources',
          request_id: 'dedup-1',
          items: [
            {
              ref: 1,
              post_id: 'p1',
              title,
              excerpt: `${title}\n${longBody}`,
              published_at: '2026-05-01',
              via: [{ round: 1, call_id: 'r1-1', tool: 'community_search', rank: 1 }],
            },
          ],
        },
        { event: 'answer_delta', request_id: 'dedup-1', text: '可以冷藏定型。[1]' },
        { event: 'done', request_id: 'dedup-1', answer: '可以冷藏定型。[1]', kind: 'answer', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: { valid: [1], invalid: [], missing: false, warning: false } },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<App />);
    await user.type(await screen.findByRole('textbox', { name: '输入生活攻略问题' }), '芝士蛋糕');
    await user.click(screen.getByRole('button', { name: '发送问题' }));

    await user.click(await screen.findByRole('button', { name: '查看第 1 轮回答的第 1 条参考资料' }));
    const panel = screen.getByLabelText('参考资料栏');
    expect(within(panel).getAllByText(title)).toHaveLength(1);
    const toggleBtn = within(panel).getByRole('button', { name: '展开全文' });
    expect(toggleBtn).toHaveAttribute('aria-expanded', 'false');
    await user.click(toggleBtn);
    expect(within(panel).getByRole('button', { name: '收起' })).toHaveAttribute('aria-expanded', 'true');
  });

  it('draws 4 distinct short questions (one per vertical) and avoids immediate repeats across refreshes', () => {
    const first = pickRandomRecommendations({}, () => 0);
    expect(first.map((item) => item.verticalKey)).toEqual(['food', 'travel', 'beauty', 'parenting']);
    for (const item of first) {
      expect(item.query.length).toBeLessThanOrEqual(32);
    }
    const prevMap = Object.fromEntries(first.map((item) => [item.verticalKey, item.query]));
    const second = pickRandomRecommendations(prevMap, () => 0);
    expect(second.map((item) => item.verticalKey)).toEqual(['food', 'travel', 'beauty', 'parenting']);
    for (let i = 0; i < first.length; i += 1) {
      expect(second[i].query).not.toBe(first[i].query);
    }
  });

  it('persists conversations across reload, restores sources/trace, and continues with context', async () => {
    const searchPayloads: Array<{ query: string; context?: { recent?: Array<{ question: string }>; pending_clarification?: string | null } }> = [];
    let reqNo = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).startsWith('/api/health')) {
        return Response.json(READY_HEALTH);
      }
      reqNo += 1;
      const body = JSON.parse(String(init?.body ?? '{}'));
      searchPayloads.push(body);
      const reqId = `hist-req-${reqNo}`;
      return makeSseResponse([
        { event: 'start', request_id: reqId, mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: body.query, provider: 'offline', model: 'local-rules' },
        { event: 'tool_start', request_id: reqId, round: 1, call_id: 'r1-1', tool: 'community_search', query: body.query, tag_ids: [] },
        { event: 'tool_end', request_id: reqId, round: 1, call_id: 'r1-1', tool: 'community_search', status: 'ok', hits: [{ post_id: `p-${reqNo}`, title: `参考帖-${reqNo}`, published_at: '2026-06-01', rank: 1 }], elapsed_ms: 9 },
        {
          event: 'sources',
          request_id: reqId,
          items: [
            { ref: 1, post_id: `p-${reqNo}`, title: `参考帖-${reqNo}`, published_at: '2026-06-01', excerpt: `来自第 ${reqNo} 次检索的真实摘录`, via: [{ round: 1, call_id: 'r1-1', tool: 'community_search', rank: 1 }] },
          ],
        },
        { event: 'answer_delta', request_id: reqId, text: `第 ${reqNo} 轮回答内容 [1]` },
        { event: 'done', request_id: reqId, answer: `第 ${reqNo} 轮回答内容 [1]`, kind: 'answer', rounds: 1, ms: 35, failed_calls: [], conflict: false, usage: [], citations: { valid: [1], invalid: [], missing: false, warning: false } },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    const firstRender = render(<App />);

    await user.type(await screen.findByRole('textbox', { name: '输入生活攻略问题' }), '黄皮怎么选粉色口红？');
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await waitFor(() => expect(screen.getByText(/第 1 轮回答内容/)).toBeInTheDocument());

    // Simulate page refresh: unmount and remount App.
    firstRender.unmount();
    render(<App />);

    // Defaults to HomeView with "最近对话" section showing the saved conversation.
    expect(await screen.findByRole('heading', { level: 1, name: '今天想查什么攻略？' })).toBeInTheDocument();
    const recentSection = screen.getByRole('region', { name: '最近对话' });
    expect(within(recentSection).getByText('黄皮怎么选粉色口红？')).toBeVisible();
    expect(screen.getByRole('button', { name: '历史对话（1 条）' })).toBeVisible();

    // Open the historical conversation from HomeView.
    await user.click(within(recentSection).getByRole('button', { name: /^黄皮怎么选粉色口红？/ }));
    await waitFor(() => expect(screen.getByText(/第 1 轮回答内容/)).toBeInTheDocument());

    // Citation opens SourcePanel with restored source excerpt, and trace is expandable.
    await user.click(screen.getByRole('button', { name: '查看第 1 轮回答的第 1 条参考资料' }));
    expect(within(screen.getByLabelText('参考资料栏')).getByText('参考帖-1')).toBeVisible();
    const traceBtn = screen.getByRole('button', { name: '已检索 1 轮 · 1 篇资料' });
    expect(traceBtn).toHaveAttribute('aria-expanded', 'false');
    await user.click(traceBtn);
    expect(traceBtn).toHaveAttribute('aria-expanded', 'true');

    // Continue the conversation and verify prior turn context is sent to /api/search.
    await user.type(screen.getByRole('textbox', { name: '输入追问内容' }), '深唇适合哪一支？');
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await waitFor(() => expect(screen.getByText(/第 2 轮回答内容/)).toBeInTheDocument());

    expect(searchPayloads).toHaveLength(2);
    expect(searchPayloads[1].context?.recent).toHaveLength(1);
    expect(searchPayloads[1].context?.recent?.[0].question).toBe('黄皮怎么选粉色口红？');
  });

  it('keeps at most 5 conversations in LRU order, does not reorder on view, and bumps on continuation', async () => {
    let reqNo = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).startsWith('/api/health')) {
        return Response.json(READY_HEALTH);
      }
      reqNo += 1;
      const body = JSON.parse(String(init?.body ?? '{}'));
      const reqId = `lru-${reqNo}`;
      return makeSseResponse([
        { event: 'start', request_id: reqId, mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: body.query, provider: 'offline', model: 'local-rules' },
        { event: 'sources', request_id: reqId, items: [] },
        { event: 'answer_delta', request_id: reqId, text: `回复 ${body.query}` },
        { event: 'done', request_id: reqId, answer: `回复 ${body.query}`, kind: 'answer', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: null },
      ]);
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    render(<App />);

    for (let i = 1; i <= 6; i += 1) {
      const box = await screen.findByRole('textbox', { name: '输入生活攻略问题' });
      await user.type(box, `主题问题-${i}`);
      await user.click(screen.getByRole('button', { name: '发送问题' }));
      await waitFor(() => expect(screen.getByText(`回复 主题问题-${i}`)).toBeInTheDocument());
      await user.click(screen.getByRole('button', { name: '新对话' }));
    }

    // Only 5 most recent conversations remain (主题问题-1 evicted).
    const recentSection = screen.getByRole('region', { name: '最近对话' });
    const titles = Array.from(recentSection.querySelectorAll('.recent-history-query')).map((el) => el.textContent);
    expect(titles).toEqual(['主题问题-6', '主题问题-5', '主题问题-4', '主题问题-3', '主题问题-2']);

    // Opening 主题问题-2 just to read should NOT reorder the list.
    await user.click(within(recentSection).getByRole('button', { name: /^主题问题-2/ }));
    await waitFor(() => expect(screen.getByText('回复 主题问题-2')).toBeInTheDocument());

    await user.click(screen.getByRole('button', { name: '历史对话（5 条）' }));
    const dialogBefore = screen.getByRole('dialog', { name: '历史对话列表' });
    const titlesBefore = Array.from(dialogBefore.querySelectorAll('.history-item-title')).map((el) => el.textContent);
    expect(titlesBefore).toEqual(['主题问题-6', '主题问题-5', '主题问题-4', '主题问题-3', '主题问题-2']);
    await user.keyboard('{Escape}');

    // Continuing 主题问题-2 bumps it to #1.
    await user.type(screen.getByRole('textbox', { name: '输入追问内容' }), '继续追问2');
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await waitFor(() => expect(screen.getByText('回复 继续追问2')).toBeInTheDocument());

    await user.click(screen.getByRole('button', { name: '历史对话（5 条）' }));
    const dialogAfter = screen.getByRole('dialog', { name: '历史对话列表' });
    const titlesAfter = Array.from(dialogAfter.querySelectorAll('.history-item-title')).map((el) => el.textContent);
    expect(titlesAfter).toEqual(['主题问题-2', '主题问题-6', '主题问题-5', '主题问题-4', '主题问题-3']);
  });

  it('restores pending clarification, guards switching while streaming, and supports single delete and clear all', async () => {
    const searchPayloads: Array<{ query: string; context?: { pending_clarification?: string | null } }> = [];
    const ctrl = makeControlledSseResponse();
    let callCount = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).startsWith('/api/health')) {
        return Response.json(READY_HEALTH);
      }
      callCount += 1;
      const body = JSON.parse(String(init?.body ?? '{}'));
      searchPayloads.push(body);
      if (callCount === 1) {
        return makeSseResponse([
          { event: 'start', request_id: 'clarify-1', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: body.query, provider: 'offline', model: 'local-rules' },
          { event: 'plan', request_id: 'clarify-1', action: 'clarify', hard: [], soft: [], question: '请问出行人数和预算？', queries: [] },
          { event: 'answer_delta', request_id: 'clarify-1', text: '请问出行人数和预算？' },
          { event: 'done', request_id: 'clarify-1', answer: '请问出行人数和预算？', kind: 'clarify', rounds: 0, failed_calls: [], conflict: false, usage: [], citations: null },
        ]);
      }
      if (callCount === 2) {
        return makeSseResponse([
          { event: 'start', request_id: 'clarify-2', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: body.query, provider: 'offline', model: 'local-rules' },
          { event: 'sources', request_id: 'clarify-2', items: [] },
          { event: 'answer_delta', request_id: 'clarify-2', text: '已结合补充条件生成攻略。' },
          { event: 'done', request_id: 'clarify-2', answer: '已结合补充条件生成攻略。', kind: 'answer', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: null },
        ]);
      }
      return ctrl.response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const user = userEvent.setup();
    const first = render(<App />);

    await user.type(await screen.findByRole('textbox', { name: '输入生活攻略问题' }), '周末去哪玩');
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await waitFor(() => expect(screen.getByText('请问出行人数和预算？')).toBeInTheDocument());

    // Simulate reload and verify pending clarification badge + restored hint + sent payload.
    first.unmount();
    render(<App />);
    const recentSection = await screen.findByRole('region', { name: '最近对话' });
    expect(within(recentSection).getByText('待补充')).toBeVisible();
    await user.click(within(recentSection).getByRole('button', { name: /^周末去哪玩/ }));
    expect(screen.getByText('正在等待补充条件，直接输入即可接续原问题')).toBeVisible();

    await user.type(screen.getByRole('textbox', { name: '输入追问内容' }), '两大一小预算1000');
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await waitFor(() => expect(screen.getByText('已结合补充条件生成攻略。')).toBeInTheDocument());
    expect(searchPayloads[1].context?.pending_clarification).toBe('周末去哪玩');

    // Start a second conversation that stays streaming, then switch via Header popover (must confirm).
    await user.click(screen.getByRole('button', { name: '新对话' }));
    await user.type(screen.getByRole('textbox', { name: '输入生活攻略问题' }), '正在流式的问题');
    await user.click(screen.getByRole('button', { name: '发送问题' }));
    await act(async () => {
      ctrl.push({ event: 'start', request_id: 'stream-3', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: '正在流式的问题', provider: 'offline', model: 'local-rules' });
      ctrl.push({ event: 'answer_delta', request_id: 'stream-3', text: '半截流式内容' });
    });
    await waitFor(() => expect(screen.getByText('半截流式内容')).toBeInTheDocument());

    await user.click(screen.getByRole('button', { name: '历史对话（2 条）' }));
    const dialog = screen.getByRole('dialog', { name: '历史对话列表' });
    await user.click(within(dialog).getByRole('button', { name: /^周末去哪玩/ }));
    expect(within(dialog).getByRole('alertdialog', { name: '确认切换历史对话' })).toBeVisible();
    await user.click(within(dialog).getByRole('button', { name: '确认切换' }));

    // Switched to 周末去哪玩, and the aborted streaming conversation is preserved in history.
    await waitFor(() => expect(screen.getByText('已结合补充条件生成攻略。')).toBeInTheDocument());
    await user.click(screen.getByRole('button', { name: '历史对话（2 条）' }));
    const dialog2 = screen.getByRole('dialog', { name: '历史对话列表' });
    expect(within(dialog2).getByText('正在流式的问题')).toBeVisible();

    // Deleting active conversation returns to HomeView.
    await user.click(within(dialog2).getByRole('button', { name: '删除对话「周末去哪玩」' }));
    expect(await screen.findByRole('heading', { level: 1, name: '今天想查什么攻略？' })).toBeInTheDocument();

    // Clear remaining history via HomeView with confirmation.
    const homeRecent = screen.getByRole('region', { name: '最近对话' });
    await user.click(within(homeRecent).getByRole('button', { name: '清空' }));
    await user.click(within(homeRecent).getByRole('button', { name: '确认清空' }));
    expect(screen.queryByRole('region', { name: '最近对话' })).not.toBeInTheDocument();
  });
});
