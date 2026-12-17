"""生成包含空行、注释和内部括号的 Java 方法长度边界样例。"""

print("class MethodSamples {")
for name, size in [("first", 100), ("second", 101)]:
    print(f"    static int {name}(int value) {{")
    print("        // 负数不参与累加")
    print("        if (value < 0)")
    print("        {")
    print("            return value; // 保留原值")
    print("        }")
    print()
    print("        /* 以下各行用于")
    print("           验证方法长度边界。 */")
    # 条件、内部括号和两处返回共占五行。
    for i in range(1, size - 4):
        print(f"        value += {i};")
    print("        return value;")
    print("    }")
print("}")
