-- Synthetic School Database Fixture (SQLite)
-- Demonstrates semantic disambiguation of `grade` and `class` across tables.

CREATE TABLE students (
    student_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    grade INTEGER NOT NULL,       -- Academic standard (10, 11, 12)
    class TEXT NOT NULL,          -- Section (A, B, C)
    email TEXT UNIQUE
);

CREATE TABLE subjects (
    subject_id INTEGER PRIMARY KEY,
    subject_code TEXT NOT NULL UNIQUE,
    subject_name TEXT NOT NULL
);

CREATE TABLE exam_results (
    result_id INTEGER PRIMARY KEY,
    student_id INTEGER NOT NULL,
    subject_id INTEGER NOT NULL,
    term TEXT NOT NULL,
    grade TEXT NOT NULL,          -- Exam result grade (A+, A, B, C)
    score INTEGER,
    FOREIGN KEY (student_id) REFERENCES students(student_id),
    FOREIGN KEY (subject_id) REFERENCES subjects(subject_id)
);

CREATE TABLE fee_details (
    fee_id INTEGER PRIMARY KEY,
    student_id INTEGER NOT NULL,
    class TEXT NOT NULL,          -- Fee category (Tuition, Transport, Lab)
    amount NUMERIC(10, 2) NOT NULL,
    paid_flag INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (student_id) REFERENCES students(student_id)
);

CREATE INDEX idx_exam_results_student ON exam_results(student_id);
CREATE INDEX idx_exam_results_grade ON exam_results(grade);
CREATE INDEX idx_fee_details_student ON fee_details(student_id);

CREATE VIEW student_exam_summary AS
SELECT
    s.student_id,
    s.grade AS academic_standard,
    s.class AS section,
    e.grade AS exam_result_grade,
    e.score
FROM students s
JOIN exam_results e ON e.student_id = s.student_id;

-- Optional synthetic rows (UDIP metadata scanner NEVER reads these by default)
INSERT INTO students (student_id, full_name, grade, class, email) VALUES
    (1, 'Asha Rao', 10, 'A', 'asha@school.example'),
    (2, 'Vikram Nair', 11, 'B', 'vikram@school.example'),
    (3, 'Meera Sen', 12, 'A', 'meera@school.example');
INSERT INTO subjects (subject_id, subject_code, subject_name) VALUES
    (101, 'MATH', 'Mathematics'),
    (102, 'PHYS', 'Physics');
INSERT INTO exam_results (result_id, student_id, subject_id, term, grade, score) VALUES
    (1, 1, 101, 'Midterm', 'A+', 96),
    (2, 2, 101, 'Midterm', 'A', 87),
    (3, 3, 102, 'Midterm', 'B', 74);
INSERT INTO fee_details (fee_id, student_id, class, amount, paid_flag) VALUES
    (1, 1, 'Tuition', 12000.00, 1),
    (2, 1, 'Transport', 3000.00, 1),
    (3, 2, 'Tuition', 12000.00, 0);
