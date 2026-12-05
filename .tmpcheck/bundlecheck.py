import runtime
b = runtime.RUNTIME_C
print("runtime.h include lines:", b.count('#include "runtime.h"'))
print("total #include lines:", b.count("#include"))
print("markers:", b.count("bundled runtime source"))
print("Value structs:", b.count("struct Value {"))
print("header guards:", b.count("LAMBDA_RUNTIME_H"))
print("bundle chars:", len(b))
print("decls:", len(runtime.RUNTIME_IR_DECLS.splitlines()))
print("sources:", [p.name for p in runtime.runtime_source_paths()])
