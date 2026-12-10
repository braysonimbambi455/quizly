import json

QUESTIONS_FILE = "questions.json"

def load_questions():
    try:
        with open(QUESTIONS_FILE, "r") as file:
            return json.load(file)
    except FileNotFoundError:
        return []

def save_questions(questions):
    with open(QUESTIONS_FILE, "w") as file:
        json.dump(questions, file, indent=4)

def take_quiz(questions):
    score = 0
    for i, question in enumerate(questions, start=1):
        print(f"\nQ{i}: {question['question']}")
        for j, option in enumerate(question['options'], start=1):
            print(f"{j}. {option}")
        
        while True:
            try:
                answer = int(input("Your answer (1-4): "))
                if 1 <= answer <= 4:
                    break
                else:
                    print("Invalid choice. Please choose a number between 1 and 4.")
            except ValueError:
                print("Invalid input. Please enter a number between 1 and 4.")
        
        if question['options'][answer - 1] == question['answer']:
            score += 1
            print("Correct!\n")
        else:
            print(f"Wrong! The correct answer was: {question['answer']}\n")
    
    print(f"You scored {score}/{len(questions)}")
    with open("quiz_results.txt", "a") as result_file:
        result_file.write(f"Score: {score}/{len(questions)}\n")

def add_question():
    question_text = input("Enter the question: ")
    options = []
    for i in range(4):
        option = input(f"Enter option {i + 1}: ")
        options.append(option)
    correct_answer = input("Enter the correct answer: ")
    
    if correct_answer not in options:
        print("Correct answer must be one of the options!")
        return
    
    question = {"question": question_text, "options": options, "answer": correct_answer}
    questions = load_questions()
    questions.append(question)
    save_questions(questions)
    print("Question added successfully!")

def main():
    # Predefined questions about Introduction to Computer basics
    default_questions = [
        {"question": "What does CPU stand for?", "options": ["Central Processing Unit", "Central Process Unit", "Computer Personal Unit", "Central Peripheral Unit"], "answer": "Central Processing Unit"},
        {"question": "Which of the following is an output device?", "options": ["Mouse", "Keyboard", "Monitor", "Scanner"], "answer": "Monitor"},
        {"question": "What is the main function of RAM?", "options": ["Store data permanently", "Execute commands", "Temporarily store data", "Process data"], "answer": "Temporarily store data"},
        {"question": "Which of these is a type of software?", "options": ["Hardware", "Operating System", "CPU", "Router"], "answer": "Operating System"},
        {"question": "Which key is used to refresh a webpage?", "options": ["F5", "F1", "F10", "Ctrl + R"], "answer": "F5"}
    ]
    save_questions(default_questions)  # Ensure questions are preloaded
    
    while True:
        print("\nQuiz Application - Introduction to Computer")
        print("1. Take the Quiz")
        print("2. Add a Question")
        print("3. Exit")
        choice = input("Choose an option: ")
        
        if choice == "1":
            questions = load_questions()
            if questions:
                take_quiz(questions)
            else:
                print("No questions available. Add some first.")
        elif choice == "2":
            add_question()
        elif choice == "3":
            print("Goodbye!")
            break
        else:
            print("Invalid choice. Please try again.")

if __name__ == "__main__":
    main()
