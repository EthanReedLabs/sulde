"""Small real-syntax inputs, not answers injected into an Agent prompt."""

SAMPLES = {
    "py": ("normalize", """class Repo(Base):
    helper: Helper
    def normalize(self, value):
        return self.helper.run(value)
"""),
    "java": ("normalize", """class Repo extends Base {
    Helper helper;
    String normalize(String value) {
        return helper.run(value);
    }
}
"""),
    "kt": ("normalize", """class Repo : Base() {
    lateinit var helper: Helper
    fun normalize(value: String): String {
        return helper.run(value)
    }
}
"""),
    "swift": ("normalize", """class Repo: Base {
    var helper: Helper
    func normalize(_ value: String) -> String {
        return helper.run(value)
    }
}
"""),
    "dart": ("normalize", """class Repo extends Base {
    Helper helper;
    String normalize(String value) {
        return helper.run(value);
    }
}
"""),
    "js": ("normalize", """class Repo extends Base {
    helper = new Helper();
    normalize(value) {
        return this.helper.run(value);
    }
}
export const transform = value => clean(value);
"""),
    "ts": ("normalize", """class Repo extends Base {
    helper: Helper;
    normalize(value: string): string {
        return this.helper.run(value);
    }
}
export const transform = (value: string): string => clean(value);
"""),
    "go": ("Normalize", """package app
type Repo struct {
    Base
    helper *Helper
}
func (r *Repo) Normalize(value string) string {
    return r.helper.Run(value)
}
"""),
    "rs": ("normalize", """struct Repo { helper: Helper }
impl Base for Repo {
    fn normalize(&self, value: String) -> String {
        self.helper.run(value)
    }
}
"""),
}

FUNCTIONS = {
    "java": "class Utility { String normalize(String value) { return clean(value); } }\n",
    "kt": "fun normalize(value: String): String { return clean(value) }\n",
    "swift": "func normalize(_ value: String) -> String { return clean(value) }\n",
    "dart": "String normalize(String value) { return clean(value); }\n",
    "js": "export const normalize = value => clean(value);\n",
    "jsx": "export const Normalize = () => <Component />;\n",
    "ts": "export const normalize = (value: string): string => clean(value);\n",
    "tsx": "export const Normalize = () => <Component />;\n",
    "go": "package app\nfunc normalize(value string) string { return clean(value) }\n",
    "rs": "pub fn normalize(value: String) -> String { clean(value) }\n",
}

# The name occurs as a value/local binding/comment, never a call/type position.
NEGATIVES = {
    "py": 'def app(Helper):\n    # class Ghost\n    return "Base normalize"\n',
    "java": 'class App { String app(String Helper) { /* class Ghost */ return "Base normalize"; } }',
    "kt": 'fun app(Helper: String): String { /* class Ghost */ return "Base normalize" }\n',
    "swift": 'func app(_ Helper: String) -> String { /* class Ghost */ return "Base normalize" }\n',
    "dart": 'String app(String Helper) { /* class Ghost */ return "Base normalize"; }\n',
    "js": 'const app = Helper => { /* class Ghost */ return "Base normalize"; };\n',
    "ts": 'const app = (Helper: string): string => { /* class Ghost */ return "Base normalize"; };\n',
    "go": 'package app\nfunc app(Helper string) string { /* class Ghost */ return "Base normalize" }\n',
    "rs": 'fn app(Helper: String) -> String { /* struct Ghost */ "Base normalize".into() }\n',
}


def substantial(suffix):
    statements = "\n".join(f'    consume(value, "marker{i}");' for i in range(8))
    if suffix == "py":
        return "def normalize(value):\n" + statements.replace(";", "") + "\n"
    wrappers = {
        "java": ('class Utility { void normalize(String value) {\n', '\n} }\n'),
        "kt": ('fun normalize(value: String) {\n', '\n}\n'),
        "swift": ('func normalize(_ value: String) {\n', '\n}\n'),
        "dart": ('void normalize(String value) {\n', '\n}\n'),
        "js": ('export const normalize = value => {\n', '\n};\n'),
        "ts": ('export const normalize = (value: string) => {\n', '\n};\n'),
        "go": ('package app\nfunc normalize(value string) {\n', '\n}\n'),
        "rs": ('pub fn normalize(value: String) {\n', '\n}\n'),
    }
    start, end = wrappers[suffix]
    return start + statements + end
