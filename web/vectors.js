/* 由 tools/sync_vectors.py 从 tests/vectors/*.json 生成，请勿手改。
 * 改了 JSON 记得重新跑：python tools/sync_vectors.py
 */
window.ITB_VECTORS = {
  "rename_cases": {
    "version": 2,
    "description": "重命名规则的共享测试向量：两端必须给出同样的结果。params 用的是前后端通信的字段名；inputs/expect 默认是不含后缀的主名，fullName 为 true 时是完整文件名。inputs 可以是字符串，也可以是 {name, dir} 对象（dir 用于「用文件夹名」规则）。",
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
      },
      {
        "id": "custom-name-single",
        "desc": "④自定义名单只写一行，所有图片用同一个主名，各自保留后缀",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "customOn": true,
          "customNames": [
            "统一名"
          ]
        },
        "inputs": [
          {
            "name": "a.png"
          },
          {
            "name": "b.jpg"
          }
        ],
        "expect": [
          "统一名.png",
          "统一名.jpg"
        ]
      },
      {
        "id": "custom-name-per-file",
        "desc": "④自定义名单逐行对应",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "customOn": true,
          "customNames": [
            "一",
            "二"
          ]
        },
        "inputs": [
          {
            "name": "a.png"
          },
          {
            "name": "b.png"
          }
        ],
        "expect": [
          "一.png",
          "二.png"
        ]
      },
      {
        "id": "custom-name-with-suffix",
        "desc": "④自定义名字里写了后缀就以它为准",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "customOn": true,
          "customNames": [
            "封面.jpg"
          ]
        },
        "inputs": [
          {
            "name": "a.png"
          }
        ],
        "expect": [
          "封面.jpg"
        ]
      },
      {
        "id": "custom-name-plus-prefix",
        "desc": "④自定义名单的结果仍然叠加 ②加前缀",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "customOn": true,
          "customNames": [
            "一"
          ],
          "prefixOn": true,
          "prefix": "p_"
        },
        "inputs": [
          {
            "name": "a.png"
          }
        ],
        "expect": [
          "p_一.png"
        ]
      },
      {
        "id": "custom-name-not-enough",
        "desc": "④自定义名单写了多行但行数少于图片数时应当报错（只写 1 行则是统一应用）",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "expectError": true,
        "params": {
          "customOn": true,
          "customNames": [
            "一",
            "二"
          ]
        },
        "inputs": [
          {
            "name": "a.png"
          },
          {
            "name": "b.png"
          },
          {
            "name": "c.png"
          }
        ]
      },
      {
        "id": "folder-name",
        "desc": "④用所在文件夹的名字当文件名",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "folderNameOn": true
        },
        "inputs": [
          {
            "name": "a.png",
            "dir": "相册"
          },
          {
            "name": "b.png",
            "dir": "子目录"
          }
        ],
        "expect": [
          "相册.png",
          "子目录.png"
        ]
      },
      {
        "id": "folder-name-plus-number",
        "desc": "④文件夹名仍然叠加 ③重新编号",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "folderNameOn": true,
          "numberOn": true,
          "startAt": 1,
          "stepBy": 1,
          "padTo": 3,
          "numberPos": "suffix",
          "numberSep": "_"
        },
        "inputs": [
          {
            "name": "a.png",
            "dir": "相册"
          }
        ],
        "expect": [
          "相册_001.png"
        ]
      },
      {
        "id": "page-pad",
        "desc": "④页码补零：只补末尾 1-2 位页码，版本号不动",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "pagePadOn": true
        },
        "inputs": [
          {
            "name": "12345_p1.jpg"
          },
          {
            "name": "12345_p10.jpg"
          },
          {
            "name": "12345_p100.jpg"
          },
          {
            "name": "v1.2.jpg"
          },
          {
            "name": "photo1.jpg"
          }
        ],
        "expect": [
          "12345_p001.jpg",
          "12345_p010.jpg",
          "12345_p100.jpg",
          "v1.2.jpg",
          "photo1.jpg"
        ]
      },
      {
        "id": "page-pad-wins",
        "desc": "④页码补零优先级最高，①②③ 整体停用",
        "impls": [
          "python",
          "web"
        ],
        "fullName": true,
        "params": {
          "pagePadOn": true,
          "prefixOn": true,
          "prefix": "x_",
          "numberOn": true
        },
        "inputs": [
          {
            "name": "p1.jpg"
          }
        ],
        "expect": [
          "p001.jpg"
        ]
      }
    ]
  }
};
