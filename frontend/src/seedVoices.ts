// 火山引擎 Seed-Realtime 可用音色目录（2026-11-26 用当前账号逐一实测通过）。
// 目录来源：火山引擎大模型音色列表（docs.volcengine.com/docs/doubao-voice/tone-list-3）。
export interface SeedVoice {
  id: string;
  name: string;
  group: '女声' | '男声' | '复刻音色';
}

export const SEED_VOICE_CATALOG: SeedVoice[] = [
  { id: 'zh_female_vv_jupiter_bigtts', name: 'Vivi（默认）', group: '女声' },
  { id: 'zh_female_vv_uranus_bigtts', name: 'Vivi 2.0', group: '女声' },
  { id: 'zh_female_xiaohe_uranus_bigtts', name: '小何', group: '女声' },
  { id: 'zh_female_kefunvsheng_uranus_bigtts', name: '客服·暖阳女声', group: '女声' },
  { id: 'zh_female_tianmeitaozi_uranus_bigtts', name: '甜美桃子', group: '女声' },
  { id: 'zh_female_qingxinnvsheng_uranus_bigtts', name: '清新女声', group: '女声' },
  { id: 'zh_female_sophie_uranus_bigtts', name: '魅力苏菲', group: '女声' },
  { id: 'zh_female_linjianvhai_uranus_bigtts', name: '邻家女孩', group: '女声' },
  { id: 'zh_female_wenroushunv_uranus_bigtts', name: '温柔淑女', group: '女声' },
  { id: 'zh_female_shuangkuaisisi_uranus_bigtts', name: '爽快思思', group: '女声' },
  { id: 'zh_female_popo_uranus_bigtts', name: '婆婆', group: '女声' },
  { id: 'zh_female_gaolengyujie_uranus_bigtts', name: '高冷御姐', group: '女声' },
  { id: 'zh_female_wenjingmaomao_uranus_bigtts', name: '文静毛毛', group: '女声' },
  { id: 'zh_female_tianmeixiaoyuan_uranus_bigtts', name: '甜美小源', group: '女声' },
  { id: 'zh_female_tiexinnvsheng_uranus_bigtts', name: '贴心女声', group: '女声' },
  { id: 'zh_female_kailangjiejie_uranus_bigtts', name: '开朗姐姐', group: '女声' },
  { id: 'zh_female_qinqienv_uranus_bigtts', name: '亲切女声', group: '女声' },
  { id: 'zh_female_jitangmei_uranus_bigtts', name: '鸡汤妹妹', group: '女声' },
  { id: 'zh_female_zhixingnv_uranus_bigtts', name: '知性女声', group: '女声' },
  { id: 'zh_female_tvbnv_uranus_bigtts', name: 'TVB 女声', group: '女声' },
  { id: 'zh_female_qiaopinv_uranus_bigtts', name: '俏皮女声', group: '女声' },
  { id: 'zh_male_liufei_uranus_bigtts', name: '刘飞', group: '男声' },
  { id: 'zh_male_taocheng_uranus_bigtts', name: '小天', group: '男声' },
  { id: 'zh_male_yangguangqingnian_uranus_bigtts', name: '阳光青年', group: '男声' },
  { id: 'zh_male_cixingjieshuonan_uranus_bigtts', name: '磁性解说男声', group: '男声' },
  { id: 'zh_male_m191_uranus_bigtts', name: '云舟', group: '男声' },
  { id: 'zh_male_qingshuangnanda_uranus_bigtts', name: '清爽男大', group: '男声' },
  { id: 'zh_male_yuanboxiaoshu_uranus_bigtts', name: '渊博小叔', group: '男声' },
  { id: 'zh_male_wennuanahu_uranus_bigtts', name: '温暖阿虎', group: '男声' },
  { id: 'zh_male_ruyaqingnian_uranus_bigtts', name: '儒雅青年', group: '男声' },
  { id: 'zh_male_shenyeboke_uranus_bigtts', name: '深夜播客', group: '男声' },
  { id: 'zh_male_dongfanghaoran_uranus_bigtts', name: '东方浩然', group: '男声' },
  { id: 'zh_male_yizhipiannan_uranus_bigtts', name: '译制片男', group: '男声' },
  { id: 'zh_male_ruyayichen_uranus_bigtts', name: '儒雅逸辰', group: '男声' },
  { id: 'zh_male_jieshuoxiaoming_uranus_bigtts', name: '解说小明', group: '男声' },
  { id: 'zh_male_kuailexiaodong_uranus_bigtts', name: '快乐小东', group: '男声' },
  { id: 'zh_male_beijingxiaoye_emo_v2_mars_bigtts', name: '北京小爷（1.0 情感）', group: '男声' },
  { id: 'S_9607U0Zl2', name: '当前复刻音色', group: '复刻音色' },
];
