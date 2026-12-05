<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">中药材种植溯源管理平台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">种植户、质检员和采购商协作管理中药材从种源选育、田间管理、采收加工到流通溯源的全链条数据，确保每批药材可追溯至具体地块与农事操作。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "种源管理", path: "/seed_source" }, { label: "地块台账", path: "/plot" }, { label: "农事记录", path: "/cultivation" }, { label: "农药施用", path: "/pesticide" }, { label: "施肥管理", path: "/fertilizer" }, { label: "灌溉排涝", path: "/irrigation" }, { label: "生长观测", path: "/growth" }, { label: "采收记录", path: "/harvest" }, { label: "产地加工", path: "/processing" }, { label: "质量检测", path: "/quality_test" }, { label: "仓储管理", path: "/warehouse" }, { label: "仓批迁移", path: "/migration" }, { label: "溯源码", path: "/trace_code" }, { label: "认证管理", path: "/certification" }, { label: "采购订单", path: "/purchase" }, { label: "出库发运", path: "/shipment" }, { label: "退货处理", path: "/return_order" }, { label: "行情监测", path: "/price_trend" }, { label: "产量年报", path: "/annual_output" }]
</script>
