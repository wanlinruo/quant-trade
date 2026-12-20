import { APP_NAV, APP_PAGES, pageByKey } from './nav'

test('应用导航增加唯一资讯入口，行情组顺序和搜索一致', () => {
  expect(APP_NAV.find(g => g.group === '行情')?.pages.map(p => p.key)).toEqual(['market', 'news', 'sector', 'board'])
  expect(APP_PAGES).toHaveLength(21)
  expect(new Set(APP_PAGES.map(p => p.key)).size).toBe(21)
  expect(pageByKey('news')).toMatchObject({ group: '行情', label: '资讯中心', phase: 3, legacy: null })
})
