/* 在 Pages 上用静态快照响应页面的只读查询。 */
const radarFetch = (() => {
  const dataRoot = new URL('data/', document.currentScript.src);
  const snapshots = new Map();

  function read(path) {
    if (!snapshots.has(path)) {
      const request = window.fetch(new URL(path + '.json', dataRoot)).then(response => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      }).catch(error => {
        snapshots.delete(path);
        throw error;
      });
      snapshots.set(path, request);
    }
    return snapshots.get(path);
  }

  function ordered(dataset, key) {
    if (!Object.hasOwn(dataset.orders, key)) return dataset.items;
    const itemsByCode = new Map(dataset.items.map(item => [item.code, item]));
    return dataset.orders[key].map(code => itemsByCode.get(code));
  }

  function fundMatches(dataset, item, query, matches) {
    const quick = query.get('quick');
    const share = query.get('share_class');
    const quality = query.get('data_quality');
    const max = query.get('max_limit');
    return matches(item.code, item.name, ...dataset.keywords[item.code])
      && (!quick || (Object.hasOwn(dataset.quick_filters, quick)
        && dataset.quick_filters[quick].some(name => item.name.includes(name))))
      && (!share || item.share_class === (share === '无' ? '-' : share))
      && ['purchase_status', 'sale_status', 'limit_state'].every(field =>
        !query.get(field) || item[field] === query.get(field))
      && (!quality || !Object.hasOwn(dataset.quality_filters, quality)
        || dataset.quality_filters[quality].includes(item.code))
      && (!max || (item.purchase_status === 'purchasable' && item.sale_status === 'on_sale'
        && item.limit_state === 'known_amount' && item.daily_limit_yuan != null
        && item.daily_limit_yuan <= Number(max)));
  }

  function etfMatches(dataset, item, query, matches) {
    const exchange = query.get('exchange');
    const target = query.get('tracking_target');
    const alias = target?.replace(/[\s_-]+/g, '').toUpperCase();
    const canonical = Object.hasOwn(dataset.target_aliases, alias) && dataset.target_aliases[alias];
    return matches(item.code, item.name, item.official_name)
      && (!exchange || exchange === item.exchange)
      && (!target || (canonical ? item.tracking_target_id === canonical
        : item.tracking_target === target));
  }

  function paginate(path, dataset, query) {
    const term = (query.get('q') || '').toUpperCase();
    const matches = (...fields) => !term
      || fields.some(value => String(value ?? '').toUpperCase().includes(term));
    let items;
    if (path === 'qdii') {
      items = ordered(dataset, query.get('sort')).filter(item => fundMatches(dataset, item, query, matches));
    } else if (path === 'etfs') {
      items = ordered(dataset, query.get('sort')).filter(item => etfMatches(dataset, item, query, matches));
    } else {
      items = dataset.items.filter(item => matches(item.fund_code, item.name, item.title));
    }
    const limit = Number(query.get('limit')) || (path === 'announcements' ? 50 : 20);
    const offset = Number(query.get('offset')) || 0;
    const {orders, quality_filters, keywords, quick_filters, target_aliases, ...metadata} = dataset;
    return {...metadata, total_count: items.length, limit, offset, items: items.slice(offset, offset + limit)};
  }

  return async input => {
    const url = new URL(input, window.location.href);
    const path = url.pathname.slice('/api/'.length);
    if (!/^\/api\/(?:qdii|etfs|announcements|stats|trends|dashboard|bootstrap|(?:compare|etfs)\/\d{6}|targets\/[a-z0-9-]+)$/.test(url.pathname)) {
      return new Response(null, {status: 404});
    }
    try {
      const dataset = await read(path);
      const result = ['qdii', 'etfs', 'announcements'].includes(path)
        ? paginate(path, dataset, url.searchParams) : dataset;
      return Response.json(result);
    } catch (error) {
      if (error.message === 'HTTP 404') return new Response(null, {status: 404});
      throw error;
    }
  };
})();
