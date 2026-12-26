/* ============================================================
   vectors-check.js —— 不开浏览器跑共享测试向量

   用法：
       node web/tests/vectors-check.js

   加载的是真实的网页端模块（js/util.js、js/rename.js）和生成的
   vectors.js，规则一旦和 Python 内核跑出不同结果，这里就会报错。
   ============================================================ */

'use strict';

const path = require('path');

global.window = global;
require(path.join(__dirname, '..', 'js', 'util.js'));
require(path.join(__dirname, '..', 'js', 'rename.js'));
require(path.join(__dirname, '..', 'vectors.js'));

const vectors = global.window.ITB_VECTORS || {};
let passed = 0;
let failed = 0;
let skipped = 0;

for (const file of Object.keys(vectors)) {
  const cases = vectors[file].cases || [];
  for (const testCase of cases) {
    if ((testCase.impls || []).indexOf('web') < 0) {
      skipped++;
      console.log('SKIP  ' + testCase.id + '  （网页端尚未实现）');
      continue;
    }
    const got = global.window.ITB.rename.mapNames(
      testCase.inputs, testCase.params || {});
    const want = testCase.expect;
    const same = got.length === want.length &&
      got.every((value, index) => value === want[index]);
    if (same) {
      passed++;
      console.log('PASS  ' + testCase.id);
    } else {
      failed++;
      console.log('FAIL  ' + testCase.id + '  — ' + (testCase.desc || ''));
      console.log('      期望: ' + JSON.stringify(want));
      console.log('      实际: ' + JSON.stringify(got));
    }
  }
}

console.log('\n通过 ' + passed + ' 个，跳过 ' + skipped + ' 个，失败 ' + failed + ' 个');
if (failed) process.exitCode = 1;
