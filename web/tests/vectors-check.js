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
    let got;
    if (testCase.fullName) {
      got = (testCase.inputs || []).map(function (item, index) {
        const name = typeof item === 'string' ? item : (item.name || '');
        const dir = typeof item === 'string' ? '' : (item.dir || '');
        return global.window.ITB.rename.applyName(
          name, index, testCase.inputs.length, testCase.params || {}, dir);
      });
    } else {
      got = global.window.ITB.rename.mapNames(
        testCase.inputs, testCase.params || {});
    }
    let same;
    if (testCase.expectError) {
      // 期望报错：结果里应当有空位
      same = got.some(function (value) {
        return value === null || value === undefined;
      });
    } else {
      const want = testCase.expect;
      same = got.length === want.length &&
        got.every((value, index) => value === want[index]);
    }
    if (same) {
      passed++;
      console.log('PASS  ' + testCase.id);
    } else {
      failed++;
      console.log('FAIL  ' + testCase.id + '  — ' + (testCase.desc || ''));
      if (!testCase.expectError) {
        console.log('      期望: ' + JSON.stringify(testCase.expect));
      }
      console.log('      实际: ' + JSON.stringify(got));
    }
  }
}

console.log('\n通过 ' + passed + ' 个，跳过 ' + skipped + ' 个，失败 ' + failed + ' 个');
if (failed) process.exitCode = 1;
