// 24h 复盘报告图表逻辑
// 所有颜色从 CSS 变量读取，保持主题一致性
(function () {
  var style = getComputedStyle(document.documentElement);
  var accent = style.getPropertyValue('--accent').trim();
  var accent2 = style.getPropertyValue('--accent2').trim();
  var ink = style.getPropertyValue('--ink').trim();
  var muted = style.getPropertyValue('--muted').trim();
  var rule = style.getPropertyValue('--rule').trim();
  var bg2 = style.getPropertyValue('--bg2').trim();
  var warn = style.getPropertyValue('--warn').trim();

  var commonGrid = {
    left: '8%', right: '5%', top: '12%', bottom: '10%'
  };
  var commonAxis = {
    axisLine: { lineStyle: { color: rule } },
    axisLabel: { color: muted, fontSize: 11 },
    splitLine: { lineStyle: { color: rule, type: 'dashed' } }
  };

  // ── 图1: 权益曲线 ──
  var equityEl = document.getElementById('chart-equity');
  if (equityEl) {
    var equityChart = echarts.init(equityEl, null, { renderer: 'svg' });
    // TODO: 填入实际权益数据
    // 数据来源: 定期采样 heartbeat.json 的 total_equity 或 account_manager 快照
    var equityData = {
      times: ['00:00','03:00','06:00','09:00','12:00','15:00','18:00','21:00','24:00'],
      values: [113.0, 112.5, 114.2, 113.8, 115.0, 114.5, 116.2, 115.8, 117.0]
    };
    equityChart.setOption({
      animation: false,
      tooltip: { trigger: 'axis', appendToBody: true },
      grid: commonGrid,
      xAxis: { type: 'category', data: equityData.times, ...commonAxis },
      yAxis: { type: 'value', name: 'USDT', ...commonAxis, scale: true },
      series: [{
        type: 'line',
        data: equityData.values,
        smooth: true,
        symbol: 'circle',
        symbolSize: 6,
        lineStyle: { color: accent, width: 2 },
        itemStyle: { color: accent },
        areaStyle: {
          color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
            colorStops: [
              { offset: 0, color: accent + '40' },
              { offset: 1, color: accent + '00' }
            ]
          }
        },
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { color: muted, type: 'dashed', width: 1 },
          data: [{ yAxis: 113.0, label: { formatter: '期初 113U', color: muted, fontSize: 10 } }]
        }
      }]
    });
    window.addEventListener('resize', function () { equityChart.resize(); });
  }

  // ── 图2: 策略盈亏对比 ──
  var stratEl = document.getElementById('chart-strategy');
  if (stratEl) {
    var stratChart = echarts.init(stratEl, null, { renderer: 'svg' });
    // TODO: 填入实际策略盈亏数据
    // 数据来源: SELECT strategy_name, SUM(pnl_usdt) FROM trades GROUP BY strategy_name
    var stratData = [
      { name: 'trend', value: 3.5 },
      { name: 'scalping', value: 1.2 },
      { name: 'grid', value: 0 },
      { name: 'manual_override', value: 0 }
    ];
    stratChart.setOption({
      animation: false,
      tooltip: { trigger: 'item', appendToBody: true },
      grid: commonGrid,
      xAxis: { type: 'category', data: stratData.map(function (d) { return d.name; }), ...commonAxis },
      yAxis: { type: 'value', name: 'USDT', ...commonAxis },
      series: [{
        type: 'bar',
        data: stratData.map(function (d) {
          return {
            value: d.value,
            itemStyle: { color: d.value >= 0 ? accent : accent2 }
          };
        }),
        barWidth: '40%',
        label: {
          show: true,
          position: 'top',
          color: ink,
          fontSize: 11,
          formatter: function (p) { return p.value >= 0 ? '+' + p.value : p.value; }
        }
      }]
    });
    window.addEventListener('resize', function () { stratChart.resize(); });
  }

  // ── 图3: 趋势阶段分布 ──
  var phaseEl = document.getElementById('chart-phase');
  if (phaseEl) {
    var phaseChart = echarts.init(phaseEl, null, { renderer: 'svg' });
    // TODO: 填入实际 phase 分布
    // 数据来源: data/trend_phase_cache.json 或 signal_generator_history
    var phaseData = [
      { name: 'breakout', value: 8 },
      { name: 'accelerating', value: 12 },
      { name: 'continuing', value: 25 },
      { name: 'exhausting', value: 6 }
    ];
    var phaseColors = [accent, accent + 'cc', muted, accent2];
    phaseChart.setOption({
      animation: false,
      tooltip: { trigger: 'item', appendToBody: true },
      legend: {
        bottom: 0,
        textStyle: { color: muted, fontSize: 11 }
      },
      series: [{
        type: 'pie',
        radius: ['35%', '60%'],
        center: ['50%', '45%'],
        data: phaseData.map(function (d, i) {
          return { name: d.name, value: d.value, itemStyle: { color: phaseColors[i] } };
        }),
        label: {
          color: ink,
          fontSize: 11,
          formatter: '{b}\n{c}次 ({d}%)'
        }
      }]
    });
    window.addEventListener('resize', function () { phaseChart.resize(); });
  }

  // ── 图4: 交易时段热力图 ──
  var heatEl = document.getElementById('chart-heatmap');
  if (heatEl) {
    var heatChart = echarts.init(heatEl, null, { renderer: 'svg' });
    // TODO: 填入实际时段盈亏数据
    // 数据来源: SELECT hour(exit_time), direction, SUM(pnl_usdt) FROM trades GROUP BY 1,2
    var hours = [];
    for (var h = 0; h < 24; h++) hours.push(h + ':00');
    var dirs = ['long', 'short'];
    // 生成占位数据
    var heatData = [];
    for (var hi = 0; hi < 24; hi++) {
      for (var di = 0; di < 2; di++) {
        heatData.push([hi, di, '-']);
      }
    }
    heatChart.setOption({
      animation: false,
      tooltip: { appendToBody: true,
        formatter: function (p) {
          return hours[p.value[0]] + ' ' + dirs[p.value[1]] + '<br/>盈亏: ' +
            (p.value[2] === '-' ? 'N/A' : p.value[2] + ' USDT');
        }
      },
      grid: { left: '8%', right: '5%', top: '8%', bottom: '15%' },
      xAxis: {
        type: 'category', data: hours, ...commonAxis,
        axisLabel: { color: muted, fontSize: 10, interval: 2 }
      },
      yAxis: {
        type: 'category', data: dirs, ...commonAxis,
        axisLabel: { color: muted, fontSize: 11 }
      },
      visualMap: {
        min: -5, max: 5,
        calculable: false,
        orient: 'horizontal',
        left: 'center', bottom: '2%',
        textStyle: { color: muted, fontSize: 10 },
        inRange: { color: [accent2, bg2, accent] },
        outOfRange: { color: 'transparent' }
      },
      series: [{
        type: 'heatmap',
        data: heatData,
        label: {
          show: true,
          color: ink,
          fontSize: 9,
          formatter: function (p) {
            return p.value[2] === '-' ? '' : p.value[2];
          }
        },
        splitArea: { show: false },
        emphasis: { itemStyle: { shadowBlur: 10, shadowColor: 'rgba(0,0,0,0.5)' } }
      }]
    });
    window.addEventListener('resize', function () { heatChart.resize(); });
  }
})();
