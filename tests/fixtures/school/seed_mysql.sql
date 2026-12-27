-- Synthetic School Database Fixture (MySQL 8.x)
-- Connect with a read-only user when scanning into PostgreSQL metadata store.

CREATE TABLE students (
    student_id INT PRIMARY KEY,
    full_name VARCHAR(120) NOT NULL COMMENT 'Student legal full name',
    grade INT NOT NULL COMMENT 'Academic standard (10, 11, 12)',
    class CHAR(2) NOT NULL COMMENT 'Section (A, B, C)',
    email VARCHAR(160) UNIQUE
) ENGINE=InnoDB;

CREATE TABLE subjects (
    subject_id INT PRIMARY KEY,
    subject_code VARCHAR(16) NOT NULL UNIQUE,
    subject_name VARCHAR(80) NOT NULL
) ENGINE=InnoDB;

CREATE TABLE exam_results (
    result_id INT PRIMARY KEY,
    student_id INT NOT NULL,
    subject_id INT NOT NULL,
    term VARCHAR(32) NOT NULL,
    grade VARCHAR(4) NOT NULL COMMENT 'Exam result grade (A+, A, B, C)',
    score INT,
    CONSTRAINT fk_exam_student FOREIGN KEY (student_id) REFERENCES students(student_id),
    CONSTRAINT fk_exam_subject FOREIGN KEY (subject_id) REFERENCES subjects(subject_id),
    INDEX idx_exam_results_student (student_id),
    INDEX idx_exam_results_grade (grade)
) ENGINE=InnoDB;

CREATE TABLE fee_details (
    fee_id INT PRIMARY KEY,
    student_id INT NOT NULL,
    class VARCHAR(40) NOT NULL COMMENT 'Fee category (Tuition, Transport, Lab)',
    amount DECIMAL(10, 2) NOT NULL,
    paid_flag TINYINT(1) NOT NULL DEFAULT 0,
    CONSTRAINT fk_fee_student FOREIGN KEY (student_id) REFERENCES students(student_id),
    INDEX idx_fee_details_student (student_id)
) ENGINE=InnoDB;

CREATE VIEW student_exam_summary AS
SELECT
    s.student_id,
    s.grade AS academic_standard,
    s.class AS section,
    e.grade AS exam_result_grade,
    e.score
FROM students s
JOIN exam_results e ON e.student_id = s.student_id;
