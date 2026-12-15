import { describe, expect, it } from 'vitest';
import { autoLayoutGraph, defaultSopGraph, graphBounds } from '../sopGraph';

describe('SOP 图布局', () => {
  it('按依赖深度分列并保证开场在最左列', () => {
    const graph = defaultSopGraph();
    const laid = autoLayoutGraph(graph);
    expect(laid.nodes).toHaveLength(graph.nodes.length);
    const start = laid.nodes.find(node => node.id === 'start');
    const reply = laid.nodes.find(node => node.id === 'reply');
    expect(start && reply && reply.x > start.x).toBe(true);
    expect(laid.edges).toEqual(graph.edges);
  });

  it('计算包含所有节点的画布范围', () => {
    const graph = defaultSopGraph();
    const bounds = graphBounds(graph);
    expect(bounds.width).toBeGreaterThan(0);
    expect(bounds.height).toBeGreaterThan(0);
    for (const node of graph.nodes) {
      expect(node.x).toBeGreaterThanOrEqual(bounds.x);
      expect(node.x).toBeLessThanOrEqual(bounds.x + bounds.width);
      expect(node.y).toBeGreaterThanOrEqual(bounds.y);
    }
  });
});
