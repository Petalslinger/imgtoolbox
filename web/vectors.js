/* 由 tools/sync_vectors.py 从 tests/vectors/*.json 生成，请勿手改。
 * 改了 JSON 记得重新跑：python tools/sync_vectors.py
 */
window.ITB_VECTORS = {
  "rename_cases": {
    "version": 1,
    "description": "重命名规则的共享测试向量：两端必须给出同样的结果。params 用的是前后端通信的字段名；inputs/expect 是不含后缀的主名。",
    "cases": [
      {
        "id": "no-rules",
        "desc": "没启用任何规则时名字不变",
        "impls": [
          "python",
          "web"
        ],
        "params": {},
        "inputs": [
          "a",
          "b"
        ],
        "expect": [
          "a",
          "b"
        ]
      },
      {
        "id": "replace-literal-insensitive",
        "desc": "字面量替换不区分大小写，替换文本按原样写入（不会变成大写）",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "replaceOn": true,
          "find": "img",
          "replaceWith": "pic"
        },
        "inputs": [
          "IMG_001",
          "photo IMG",
          "image"
        ],
        "expect": [
          "pic_001",
          "photo pic",
          "image"
        ]
      },
      {
        "id": "replace-literal-sensitive",
        "desc": "字面量替换区分大小写",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "replaceOn": true,
          "caseSensitive": true,
          "find": "IMG",
          "replaceWith": "X"
        },
        "inputs": [
          "IMG_001",
          "img_002"
        ],
        "expect": [
          "X_001",
          "img_002"
        ]
      },
      {
        "id": "replace-regex-plain",
        "desc": "正则替换",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "replaceOn": true,
          "useRegex": true,
          "find": "(\\d+)",
          "replaceWith": "num"
        },
        "inputs": [
          "IMG_001",
          "abc"
        ],
        "expect": [
          "IMG_num",
          "abc"
        ]
      },
      {
        "id": "replace-regex-group-dollar",
        "desc": "正则替换里的分组引用用 $1（网页端原生写法，Python 端翻译后等价）",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "replaceOn": true,
          "useRegex": true,
          "find": "(\\w+)_(\\d+)",
          "replaceWith": "$2-$1"
        },
        "inputs": [
          "IMG_001",
          "shot_042"
        ],
        "expect": [
          "001-IMG",
          "042-shot"
        ]
      },
      {
        "id": "replace-regex-group-backslash",
        "desc": "分组引用用 \\1（Python 原生写法，网页端不支持）",
        "impls": [
          "python"
        ],
        "params": {
          "replaceOn": true,
          "useRegex": true,
          "find": "(\\w+)_(\\d+)",
          "replaceWith": "\\1\\2"
        },
        "inputs": [
          "IMG_001"
        ],
        "expect": [
          "IMG001"
        ]
      },
      {
        "id": "prefix",
        "desc": "加前缀",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "prefixOn": true,
          "prefix": "2024_"
        },
        "inputs": [
          "IMG_001",
          "IMG_002"
        ],
        "expect": [
          "2024_IMG_001",
          "2024_IMG_002"
        ]
      },
      {
        "id": "number-suffix",
        "desc": "重新编号加在后缀，补零三位",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "numberOn": true,
          "startAt": 1,
          "stepBy": 1,
          "padTo": 3,
          "numberPos": "suffix",
          "numberSep": "_"
        },
        "inputs": [
          "a",
          "b",
          "c"
        ],
        "expect": [
          "a_001",
          "b_002",
          "c_003"
        ]
      },
      {
        "id": "number-prefix-step",
        "desc": "重新编号放在前面，起始值 10 步长 5",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "numberOn": true,
          "startAt": 10,
          "stepBy": 5,
          "padTo": 2,
          "numberPos": "prefix",
          "numberSep": "-"
        },
        "inputs": [
          "a",
          "b"
        ],
        "expect": [
          "10-a",
          "15-b"
        ]
      },
      {
        "id": "number-desc",
        "desc": "降序编号",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "numberOn": true,
          "numberOrder": "desc",
          "startAt": 1,
          "stepBy": 1,
          "padTo": 3,
          "numberPos": "suffix",
          "numberSep": "_"
        },
        "inputs": [
          "a",
          "b",
          "c"
        ],
        "expect": [
          "a_003",
          "b_002",
          "c_001"
        ]
      },
      {
        "id": "combined",
        "desc": "①查找替换 → ②加前缀 → ③重新编号，按顺序叠加",
        "impls": [
          "python",
          "web"
        ],
        "params": {
          "replaceOn": true,
          "find": "IMG",
          "replaceWith": "P",
          "prefixOn": true,
          "prefix": "x_",
          "numberOn": true,
          "startAt": 1,
          "stepBy": 1,
          "padTo": 2,
          "numberPos": "suffix",
          "numberSep": "-"
        },
        "inputs": [
          "IMG_001",
          "IMG_002"
        ],
        "expect": [
          "x_P_001-01",
          "x_P_002-02"
        ]
      }
    ]
  }
};
