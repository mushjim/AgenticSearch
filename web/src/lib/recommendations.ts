export type VerticalKey = 'food' | 'travel' | 'beauty' | 'parenting';

export interface RecommendedQuestion {
  label: string;
  vertical: string;
  verticalKey: VerticalKey;
  query: string;
}

const STORAGE_KEY = 'agentic_search_last_recommendations_v1';

export const VERTICAL_ORDER: readonly VerticalKey[] = [
  'food',
  'travel',
  'beauty',
  'parenting',
];

/**
 * Simple, short corpus-backed questions per vertical sourced from
 * config/retrieval_cases.json and config/dev_cases.json.
 */
export const RECOMMENDATION_POOLS: Record<VerticalKey, readonly RecommendedQuestion[]> = {
  food: [
    { label: '免烤箱芝士蛋糕', vertical: '美食', verticalKey: 'food', query: '不用烤箱怎么做芝士蛋糕？' },
    { label: '硅谷山顶露台餐厅', vertical: '美食', verticalKey: 'food', query: '硅谷哪里适合情侣晚上在山顶露台用餐看灯光？' },
    { label: '香兰与葡式蛋挞', vertical: '美食', verticalKey: 'food', query: '圣何塞越南城哪家店有香兰和葡式两款蛋挞？' },
    { label: '焦糖芝士黄油用量', vertical: '美食', verticalKey: 'food', query: '没有烘焙设备，八寸焦糖芝士甜点需要多少克黄油？' },
    { label: '徐汇日式蘸面', vertical: '美食', verticalKey: 'food', query: '徐汇的58元日式蘸面套餐能选辣汤吗？' },
    { label: '微波炉红薯叶', vertical: '美食', verticalKey: 'food', query: '用微波炉做200克红薯叶，中途要不要把水倒掉？' },
  ],
  travel: [
    { label: '八达岭交通', vertical: '旅游', verticalKey: 'travel', query: '去八达岭长城怎么坐高铁？' },
    { label: '八达岭南北城对比', vertical: '旅游', verticalKey: 'travel', query: '坐高铁到八达岭后，北城和南城哪边比较省力？' },
    { label: '薄荷岛看海龟', vertical: '旅游', verticalKey: 'travel', query: '薄荷岛出海坐螃蟹船去哪里能看海龟和断层？' },
    { label: '八达岭前门直通车', vertical: '旅游', verticalKey: 'travel', query: '去八达岭的直通车在前门哪里上车，是否安排购物？' },
    { label: '洱海生态廊道骑行', vertical: '旅游', verticalKey: 'travel', query: '大理洱海生态廊道能骑外面的车进去吗，每小时租金多少？' },
    { label: '深圳北去屯门三圣', vertical: '旅游', verticalKey: 'travel', query: '深圳北出发带孩子去香港屯门三圣，怎么转屯马线？' },
    { label: '地坛与五道营路线', vertical: '旅游', verticalKey: 'travel', query: '地坛公园到五道营胡同的游览顺序是什么？坐地铁在哪个出口下车？' },
  ],
  beauty: [
    { label: '黄皮选口红', vertical: '美妆', verticalKey: 'beauty', query: '黄皮怎么选粉色口红？' },
    { label: '香奈儿84号唇釉', vertical: '美妆', verticalKey: 'beauty', query: '香奈儿84号炫光唇釉厚涂偏什么色，带闪吗？' },
    { label: '美迪惠尔补水面膜', vertical: '美妆', verticalKey: 'beauty', query: '美迪惠尔补水面膜膜布薄不薄，刚敷时体验如何？' },
    { label: '精华与精粹水顺序', vertical: '美妆', verticalKey: 'beauty', query: '混皮秋冬叠加兰蔻小黑瓶和海蓝之谜精粹水，先上哪一个？' },
    { label: '暖皮深唇挑粉色', vertical: '美妆', verticalKey: 'beauty', query: '肤色偏暖嘴唇底色重，想涂粉嫩一点又不显黑怎么挑？' },
    { label: '兰蔻小蛮腰粉金管', vertical: '美妆', verticalKey: 'beauty', query: '兰蔻小蛮腰粉金管实际用了半个月感受如何？' },
  ],
  parenting: [
    { label: '宝宝夜奶', vertical: '育儿', verticalKey: 'parenting', query: '夜里给宝宝冲奶有哪些省事的准备方法？' },
    { label: '表扬孩子守信', vertical: '育儿', verticalKey: 'parenting', query: '小朋友按时归还手机，家长怎么具体表扬他信守承诺？' },
    { label: '高个子选尿布台', vertical: '育儿', verticalKey: 'parenting', query: '身高超过170，买两层带轮尿布台有哪些不方便？' },
    { label: '解放双手吸奶穿戴', vertical: '育儿', verticalKey: 'parenting', query: '挤母乳时双手总举着机器太累，穿什么能解放双手？' },
    { label: '睡前社交聊天游戏', vertical: '育儿', verticalKey: 'parenting', query: '5岁小孩在幼儿园害羞不合群，睡前能玩什么聊天游戏？' },
    { label: '凌晨泡奶不起泡', vertical: '育儿', verticalKey: 'parenting', query: '凌晨起来泡奶总是成团起泡，有什么工具可以代替手摇？' },
  ],
};

export function pickRandomRecommendations(
  previousQueries: Partial<Record<VerticalKey, string>> = {},
  rng: () => number = Math.random,
): RecommendedQuestion[] {
  return VERTICAL_ORDER.map((verticalKey) => {
    const pool = RECOMMENDATION_POOLS[verticalKey];
    const prev = previousQueries[verticalKey];
    const candidates = pool.length > 1 && prev
      ? pool.filter((item) => item.query !== prev)
      : pool;
    const list = candidates.length > 0 ? candidates : pool;
    const idx = Math.min(list.length - 1, Math.floor(rng() * list.length));
    return list[idx];
  });
}

function readPreviousQueries(): Partial<Record<VerticalKey, string>> {
  if (typeof window === 'undefined') {
    return {};
  }
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) {
      return {};
    }
    const parsed = JSON.parse(raw) as unknown;
    if (parsed && typeof parsed === 'object') {
      return parsed as Partial<Record<VerticalKey, string>>;
    }
  } catch {
    // Ignore storage access errors in restricted environments.
  }
  return {};
}

function savePreviousQueries(items: RecommendedQuestion[]): void {
  if (typeof window === 'undefined') {
    return;
  }
  try {
    const map: Partial<Record<VerticalKey, string>> = {};
    for (const item of items) {
      map[item.verticalKey] = item.query;
    }
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(map));
  } catch {
    // Ignore storage write errors.
  }
}

export function drawFreshRecommendations(): RecommendedQuestion[] {
  const prev = readPreviousQueries();
  const next = pickRandomRecommendations(prev);
  savePreviousQueries(next);
  return next;
}
